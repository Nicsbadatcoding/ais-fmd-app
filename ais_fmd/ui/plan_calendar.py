"""
A month calendar a VP can drag events around on (2026-11-27).

The Events Plan view needs three kinds of thing on one month: events the VP has
planned (solid, draggable), suggestions from past semesters (ghosted until the
VP picks them), and what is already on the club calendar (muted, read-only).
`calendar_grid` draws a calendar but cannot tell Python that something moved, so
this is its own small component, mounted inline through `st.components.v2` the
way `clickable.py` is: no iframe, so the app's colours and fonts apply.

The Python side builds the whole month as HTML (`build_markup`, pure, so it is
tested without a browser) and the component only wires behaviour onto it:

  * drag a chip onto another day            -> {"type": "move", "id", "date"}
  * click a chip (or Enter on a focused one) -> {"type": "open", "id"}
  * the + on a ghost chip                    -> {"type": "pick", "id"}
  * click an empty day                       -> {"type": "add", "date"}
  * focus a chip and press the arrow keys    -> "move" by a day (left/right) or
    a week (up/down), for people who can't drag; Enter opens it.

Every action is stamped (`json|time`) and answered once, because the component
hands the same trigger back on later reruns and a move must not repeat. Under
640px the grid gives way to a day-by-day list (seven columns shrank every title
to a letter) and moving is done in the event's edit dialog.

Colours come from `theme.tokens()` at draw time, so the calendar follows light
and dark. Month navigation is plain Streamlit buttons, kept in session state
under `{key}_month`.
"""

from __future__ import annotations

import calendar
import json
from dataclasses import dataclass
from datetime import date
from html import escape

import streamlit as st

from . import theme

PLANNED = "planned"
SUGGESTED = "suggested"
SUGGESTED_OVER = "suggested_over_budget"
CLUB = "club"
STATES = (PLANNED, SUGGESTED, SUGGESTED_OVER, CLUB)
_DRAGGABLE = {PLANNED, SUGGESTED, SUGGESTED_OVER}
_ORDER = {PLANNED: 0, SUGGESTED: 1, SUGGESTED_OVER: 2, CLUB: 3}
ACTIONS = ("move", "open", "pick", "add")


@dataclass(frozen=True)
class CalendarItem:
    id: str
    date: date
    title: str
    meta: str = ""            # plain text under the title ("$240 · ~40 people"); escaped here
    color: str | None = None  # None: the theme's muted grey
    state: str = PLANNED      # one of STATES
    tip: str = ""


@dataclass(frozen=True)
class CalendarEvent:
    type: str                 # one of ACTIONS
    id: str | None = None
    date: date | None = None


_JS = """
export default function (component) {
  const { data, parentElement, setTriggerValue } = component;
  let root = parentElement.querySelector(':scope > .ais-plan-cal');
  if (!root) {
    root = document.createElement('div');
    root.className = 'ais-plan-cal';
    parentElement.appendChild(root);
  }
  const editable = !!data.editable;
  if (root.dataset.html !== data.html) {
    root.innerHTML = data.html;
    root.dataset.html = data.html;
    const wanted = root.dataset.focus;
    if (wanted) {
      const chip = Array.from(root.querySelectorAll('.pc-chip')).find(
        (el) => el.dataset.id === wanted && el.offsetParent !== null);
      if (chip) { chip.focus(); }
    }
  }
  delete root.dataset.focus;

  const send = (action) => setTriggerValue('act', JSON.stringify(action) + '|' + Date.now());
  const pad = (n) => String(n).padStart(2, '0');
  const iso = (d) => d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
  const clearDrop = () => root.querySelectorAll('.drop, .dragging').forEach(
    (el) => el.classList.remove('drop', 'dragging'));
  let dragId = null;

  root.ondragstart = (event) => {
    const chip = event.target.closest && event.target.closest('.pc-chip[draggable="true"]');
    if (!chip || !editable) { event.preventDefault(); return; }
    dragId = chip.dataset.id;
    event.dataTransfer.setData('text/plain', dragId);
    event.dataTransfer.effectAllowed = 'move';
    chip.classList.add('dragging');
  };
  root.ondragend = () => { dragId = null; clearDrop(); };
  root.ondragover = (event) => {
    const day = dragId && event.target.closest('.pc-day[data-date]');
    if (!day || day.classList.contains('out')) { return; }
    event.preventDefault();
    event.dataTransfer.dropEffect = 'move';
    root.querySelectorAll('.drop').forEach((el) => { if (el !== day) { el.classList.remove('drop'); } });
    day.classList.add('drop');
  };
  root.ondrop = (event) => {
    const day = event.target.closest('.pc-day[data-date]');
    event.preventDefault();
    const id = dragId;
    dragId = null;
    clearDrop();
    if (id && day && !day.classList.contains('out')) { send({ type: 'move', id: id, date: day.dataset.date }); }
  };
  root.onclick = (event) => {
    const plus = event.target.closest('.pc-pick');
    if (plus) { if (editable) { send({ type: 'pick', id: plus.dataset.id }); } return; }
    const chip = event.target.closest('.pc-chip');
    if (chip) { if (chip.dataset.state !== 'club') { send({ type: 'open', id: chip.dataset.id }); } return; }
    const day = event.target.closest('.pc-day[data-date]');
    if (day && editable && !day.classList.contains('out')) { send({ type: 'add', date: day.dataset.date }); }
  };
  root.onkeydown = (event) => {
    const chip = event.target.closest && event.target.closest('.pc-chip');
    if (!chip || event.target !== chip || chip.dataset.state === 'club') { return; }
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      send({ type: 'open', id: chip.dataset.id });
      return;
    }
    const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 }[event.key];
    const holder = chip.closest('[data-date]');
    if (step && editable && holder) {
      event.preventDefault();
      const moved = new Date(holder.dataset.date + 'T12:00:00');
      moved.setDate(moved.getDate() + step);
      root.dataset.focus = chip.dataset.id;
      send({ type: 'move', id: chip.dataset.id, date: iso(moved) });
    }
  };
}
"""

try:
    _component = st.components.v2.component("ais_plan_calendar", js=_JS, isolate_styles=False)
except Exception:  # noqa: BLE001 - very old Streamlit: the calendar is drawn but can't be dragged
    _component = None


def css() -> str:
    """The stylesheet, in this session's light or dark tokens (read now, not at import)."""
    t = theme.tokens()
    return f"""
<style>
.ais-plan-cal .pc-grid {{ display:grid; grid-template-columns:repeat(7, minmax(0,1fr)); gap:6px; margin-top:.4rem; }}
.pc-dow {{ font-size:.72rem; color:{t.INK_MUTE}; text-transform:uppercase; letter-spacing:.04em; padding:0 6px; }}
.pc-day {{ background:{t.CARD}; border-radius:12px; min-height:112px; padding:6px; box-shadow:{t.SHADOW};
  display:flex; flex-direction:column; gap:4px; overflow:hidden; transition:background .12s ease; }}
.pc-day[data-empty] {{ background:transparent; box-shadow:none; border:1px solid {t.GRID}; min-height:72px; }}
.pc-day[data-we] {{ background:{t.SUBTLE}; }}
.pc-day[data-we] .pc-chip.is-club {{ background:{t.CARD}; }}
.pc-day[data-we][data-empty] {{ border-color:transparent; opacity:.8; }}
.pc-day.out {{ background:transparent; box-shadow:none; border:1px dashed {t.GRID}; min-height:72px; opacity:.45; }}
.pc-day[data-empty] .pc-num {{ color:{t.INK_MUTE}; font-weight:500; }}
.pc-day.today .pc-num {{ color:{t.ACCENT_DIM}; }}
.pc-day.today {{ outline:2px solid {t.ACCENT}; }}
.pc-day.drop {{ outline:2px dashed {t.ACCENT}; background:{t.ACCENT_TINT}; }}
.pc-editable .pc-day:not(.out) {{ cursor:copy; }}
.pc-num {{ font-size:.75rem; color:{t.INK_SOFT}; font-weight:600; }}
.pc-chip {{ position:relative; font-size:.74rem; line-height:1.2; padding:3px 6px; border-radius:6px;
  background:{t.SUBTLE}; border-left:3px solid var(--c); color:{t.INK}; overflow:hidden; }}
.pc-chip b {{ display:-webkit-box; -webkit-box-orient:vertical; -webkit-line-clamp:2; font-weight:600; overflow:hidden;
  overflow-wrap:anywhere; }}
.pc-meta {{ display:block; color:{t.INK_MUTE}; font-size:.68rem; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
.pc-chip.is-planned {{ background:{t.SUBTLE}; background:color-mix(in srgb, var(--c) 16%, {t.CARD}); cursor:grab; }}
.pc-chip.is-suggested, .pc-chip.is-suggested_over_budget {{ background:{t.SUBTLE}; border:1.5px dashed {t.INK_MUTE};
  border-left-width:3px; opacity:.72; color:{t.INK_MUTE}; cursor:grab; padding-right:22px; }}
.pc-chip.is-suggested_over_budget {{ opacity:.45; border-style:dotted; }}
.pc-chip.is-suggested:hover, .pc-chip.is-suggested_over_budget:hover {{ opacity:.9; }}
.pc-chip.is-club {{ background:{t.SUBTLE}; color:{t.INK_MUTE}; font-size:.7rem; border-left-color:{t.INK_MUTE}; cursor:default; opacity:.85; }}
.pc-chip.is-club b {{ font-weight:500; }}
.pc-chip.dragging {{ opacity:.35; }}
.pc-chip:focus-visible, .pc-pick:focus-visible {{ outline:2px solid {t.ACCENT}; outline-offset:1px; }}
.pc-pick {{ position:absolute; top:2px; right:2px; width:18px; height:18px; border-radius:9px; border:0; padding:0;
  background:{t.GRID}; color:{t.INK_SOFT}; font-size:.8rem; line-height:18px; cursor:pointer; }}
.pc-agenda {{ display:none; margin-top:.5rem; }}
.pc-agenda-day {{ display:flex; gap:12px; padding:10px 12px; background:{t.CARD}; border-radius:12px;
  box-shadow:{t.SHADOW}; margin-bottom:8px; }}
.pc-agenda-day.today {{ outline:2px solid {t.ACCENT}; }}
.pc-agenda-date {{ flex:0 0 44px; text-align:center; color:{t.INK_SOFT}; line-height:1.1; }}
.pc-agenda-date b {{ display:block; font-size:1.25rem; color:{t.INK}; }}
.pc-agenda-date span {{ font-size:.7rem; text-transform:uppercase; letter-spacing:.04em; }}
.pc-agenda-items {{ flex:1; min-width:0; display:flex; flex-direction:column; gap:6px; }}
.pc-agenda .pc-chip {{ font-size:.85rem; padding:6px 8px; cursor:pointer; }}
.pc-agenda .pc-chip b {{ display:block; }}
.pc-agenda .pc-chip.is-suggested, .pc-agenda .pc-chip.is-suggested_over_budget {{ padding-right:28px; }}
.pc-agenda .pc-meta {{ font-size:.75rem; }}
.pc-agenda-empty {{ color:{t.INK_MUTE}; font-size:.85rem; padding:4px 2px; }}
/* Narrow pane (about 1100px and below): the sidebar drops under the calendar instead of squeezing it. */
@media (max-width: 1100px) {{
  [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .ais-plan-split) {{ flex-wrap:wrap; }}
  [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .ais-plan-split) > [data-testid="stColumn"] {{
    flex:1 1 100% !important; width:100% !important; min-width:100% !important; }}
  /* The budget figures wrap to two rows of three instead of clipping their labels. */
  [class*="st-key-"][class*="-event-plan-fit"] [data-testid="stHorizontalBlock"] {{ flex-wrap:wrap; row-gap:.75rem; }}
  [class*="st-key-"][class*="-event-plan-fit"] [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {{
    flex:1 1 30% !important; min-width:30% !important; }}
}}
@media (max-width: 640px) {{
  .ais-plan-cal .pc-grid {{ display:none; }}
  .pc-agenda {{ display:block; }}
}}
</style>
"""


def legend_markup() -> str:
    """A one-line key to the four chip styles, in this session's colours."""
    t = theme.tokens()
    swatch = "display:inline-block;width:22px;height:10px;border-radius:3px;margin-right:5px;vertical-align:middle;"
    items = [
        ("Planned", f"{swatch}background:{t.ACCENT};"),
        ("Suggested", f"{swatch}background:{t.SUBTLE};border:1.5px dashed {t.INK_MUTE};opacity:.8;box-sizing:border-box;"),
        ("Over budget", f"{swatch}background:{t.SUBTLE};border:1.5px dotted {t.INK_MUTE};opacity:.45;box-sizing:border-box;"),
        ("Club calendar", f"{swatch}background:{t.SUBTLE};border-left:3px solid {t.INK_MUTE};box-sizing:border-box;"),
    ]
    body = "".join(f'<span style="margin-right:14px"><i style="{style}"></i>{label}</span>' for label, style in items)
    return f'<div class="pc-legend" style="font-size:.78rem;color:{t.INK_SOFT};margin:.2rem 0">{body}</div>'


def parse_trigger(raw: object) -> CalendarEvent | None:
    """`'{"type":"move",...}|1700000000000'` -> an event; anything malformed -> None."""
    if raw in (None, ""):
        return None
    text = str(raw).rsplit("|", 1)[0]
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or payload.get("type") not in ACTIONS:
        return None
    day = None
    if payload.get("date"):
        try:
            day = date.fromisoformat(str(payload["date"])[:10])
        except ValueError:
            return None
    ident = payload.get("id")
    kind = payload["type"]
    if kind in ("move", "open", "pick") and not ident:
        return None
    if kind in ("move", "add") and day is None:
        return None
    return CalendarEvent(type=kind, id=str(ident) if ident else None, date=day)


def _chip_html(item: CalendarItem, *, editable: bool) -> str:
    state = item.state if item.state in STATES else PLANNED
    # Ghosts are neutral grey whatever the committee's colour: only planned chips carry it.
    color = (item.color if state == PLANNED else None) or theme.tokens().INK_MUTE
    draggable = editable and state in _DRAGGABLE
    attrs = [
        f'class="pc-chip is-{state}"',
        f'style="--c:{escape(color, quote=True)}"',
        f'data-id="{escape(item.id, quote=True)}"',
        f'data-state="{state}"',
        f'title="{escape(item.tip or item.title, quote=True)}"',
    ]
    if state != CLUB:
        attrs += ['tabindex="0"', 'role="group"']
    if draggable:
        attrs.append('draggable="true"')
    plus = ""
    if state in (SUGGESTED, SUGGESTED_OVER) and editable:
        plus = (f'<button type="button" class="pc-pick" data-id="{escape(item.id, quote=True)}" '
                f'title="Add to plan" aria-label="Add {escape(item.title, quote=True)} to the plan">+</button>')
    meta = escape(item.meta) if item.meta else "&nbsp;"
    return f'<div {" ".join(attrs)}><b>{escape(item.title)}</b><span class="pc-meta">{meta}</span>{plus}</div>'


def build_markup(
    month: date,
    items: list[CalendarItem],
    *,
    editable: bool = True,
    today: date | None = None,
) -> str:
    """The month as HTML: the grid, and the day-by-day list that replaces it on a phone."""
    today = today or date.today()
    by_day: dict[date, list[CalendarItem]] = {}
    for item in sorted(items, key=lambda i: (_ORDER.get(i.state, 9), i.title.lower(), i.id)):
        by_day.setdefault(item.date, []).append(item)

    cells = [f'<div class="pc-dow">{name}</div>' for name in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")]
    for week in calendar.Calendar().monthdatescalendar(month.year, month.month):
        for day in week:
            inside = day.month == month.month
            chips = "".join(_chip_html(i, editable=editable) for i in by_day.get(day, [])) if inside else ""
            classes = "pc-day" + ("" if inside else " out") + (" today" if day == today else "")
            flags = (" data-we" if day.weekday() >= 5 else "") + (" data-empty" if inside and not chips else "")
            number = day.day if inside else ""
            cells.append(f'<div class="{classes}" data-date="{day.isoformat()}"{flags}><span class="pc-num">{number}</span>{chips}</div>')

    days = sorted(d for d in by_day if d.year == month.year and d.month == month.month)
    if days:
        rows = []
        for day in days:
            rows.append(
                f'<div class="pc-agenda-day{" today" if day == today else ""}" data-date="{day.isoformat()}">'
                f'<div class="pc-agenda-date"><span>{day:%a}</span><b>{day.day}</b></div>'
                f'<div class="pc-agenda-items">{"".join(_chip_html(i, editable=editable) for i in by_day[day])}</div></div>'
            )
        agenda = f'<div class="pc-agenda">{"".join(rows)}</div>'
    else:
        agenda = '<div class="pc-agenda"><div class="pc-agenda-empty">Nothing on this month.</div></div>'
    label = f"{month:%B %Y} calendar" + (": drag a chip to move it, or focus one and use the arrow keys" if editable else "")
    return (
        css()
        + f'<div class="pc-wrap{" pc-editable" if editable else ""}" aria-label="{escape(label, quote=True)}">'
        + f'<div class="pc-grid">{"".join(cells)}</div>{agenda}</div>'
    )


def _step(month: date, delta: int) -> date:
    index = month.year * 12 + (month.month - 1) + delta
    return date(index // 12, index % 12 + 1, 1)


def _shift_month(state_key: str, delta: int, low: date | None, high: date | None) -> None:
    current = st.session_state[state_key]
    new = _step(current, delta)
    if (low is not None and new < low.replace(day=1)) or (high is not None and new > high.replace(day=1)):
        return
    st.session_state[state_key] = new


def _go_today(state_key: str, today: date, low: date | None, high: date | None) -> None:
    target = today.replace(day=1)
    if low is not None and target < low.replace(day=1):
        target = low.replace(day=1)
    if high is not None and target > high.replace(day=1):
        target = high.replace(day=1)
    st.session_state[state_key] = target


def shown_month(key: str) -> date | None:
    """The month the calendar under `key` is showing (None before its first draw)."""
    return st.session_state.get(f"{key}_month")


def plan_calendar(
    month: date,
    items: list[CalendarItem],
    *,
    key: str,
    editable: bool = True,
    min_month: date | None = None,
    max_month: date | None = None,
    today: date | None = None,
) -> CalendarEvent | None:
    """
    Draw the month and return what the person did this run, if anything.

    `month` is the month to start on (a later run keeps whichever month they
    navigated to); `min_month`/`max_month` stop the arrows at the semester's
    edges. Returns None when nothing new happened: a stamp that was already
    answered (a rerun hands the same trigger back) is dropped. A read-only
    calendar (`editable=False`) only ever returns "open".
    """
    today = today or date.today()
    state_key = f"{key}_month"
    if state_key not in st.session_state:
        st.session_state[state_key] = month.replace(day=1)
    current: date = st.session_state[state_key]

    left, middle, mid2, right = st.columns([1, 3, 1.2, 1], vertical_alignment="center")
    left.button("", icon=":material/chevron_left:", key=f"{key}_prev", help="Previous month",
                on_click=_shift_month, args=(state_key, -1, min_month, max_month),
                disabled=min_month is not None and current <= min_month.replace(day=1), width="stretch")
    middle.markdown(f"<div style='text-align:center;font-weight:600'>{current:%B %Y}</div>", unsafe_allow_html=True)
    mid2.button("Today", key=f"{key}_today", on_click=_go_today, args=(state_key, today, min_month, max_month),
                width="stretch")
    right.button("", icon=":material/chevron_right:", key=f"{key}_next", help="Next month",
                 on_click=_shift_month, args=(state_key, 1, min_month, max_month),
                 disabled=max_month is not None and current >= max_month.replace(day=1), width="stretch")

    markup = build_markup(current, items, editable=editable, today=today)
    if _component is None:
        st.html(markup)
        return None
    try:
        result = _component(data={"html": markup, "editable": editable}, key=f"{key}_c",
                            on_act_change=lambda: None)
    except Exception:  # noqa: BLE001 - e.g. a test runner without component support
        st.html(markup)
        return None
    raw = getattr(result, "act", None)
    if raw in (None, ""):
        return None
    seen_key = f"_plan_calendar_seen_{key}"
    if st.session_state.get(seen_key) == raw:
        return None
    st.session_state[seen_key] = raw
    event = parse_trigger(raw)
    if event is None or (not editable and event.type != "open"):
        return None
    return event
