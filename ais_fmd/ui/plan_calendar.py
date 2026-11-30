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
  * keyboard: one chip is a tab stop (roving tabindex); the arrow keys move
    FOCUS between chips and days, Alt+arrow (or Shift+arrow) moves the focused
    event by a day (left/right) or a week (up/down), Enter opens a chip or adds
    on a day, "+" adds a suggestion. A persistent polite live region announces
    what Python tells it in `announce`.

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
    detail: str = ""          # plain words for the screen-reader name ("$378, about 83 people"); meta when empty
    warn: bool = False        # an amber dot before the meta (a cost that isn't known yet)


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
  // A persistent live region: appended once, never inside the html that gets replaced.
  let live = parentElement.querySelector(':scope > .ais-plan-live');
  if (!live) {
    live = document.createElement('div');
    live.className = 'ais-plan-live';
    live.setAttribute('role', 'status');
    live.setAttribute('aria-live', 'polite');
    live.setAttribute('aria-atomic', 'true');
    live.style.cssText = 'position:absolute;width:1px;height:1px;margin:-1px;padding:0;overflow:hidden;' +
      'clip:rect(0 0 0 0);white-space:nowrap;border:0';
    parentElement.appendChild(live);
  }
  if (data.announce && live.dataset.last !== data.announce) {
    live.dataset.last = data.announce;
    live.textContent = '';
    const words = data.announce;
    setTimeout(() => { live.textContent = words; }, 60);
  }
  const editable = !!data.editable;
  const visible = (el) => el.offsetParent !== null;
  const stops = () => Array.from(root.querySelectorAll('.pc-day[data-date]:not(.out), .pc-chip')).filter(visible);
  const chipById = (id) => Array.from(root.querySelectorAll('.pc-chip')).find(
    (el) => el.dataset.id === id && visible(el));
  const rove = (el) => {
    root.querySelectorAll('[tabindex="0"]').forEach((n) => n.setAttribute('tabindex', '-1'));
    el.setAttribute('tabindex', '0');
  };
  const focusStop = (el) => { if (el) { rove(el); el.focus(); } };

  if (root.dataset.html !== data.html) {
    root.innerHTML = data.html;
    root.dataset.html = data.html;
    const wanted = root.dataset.focus;
    if (wanted) {
      const chip = chipById(wanted);
      if (chip) { focusStop(chip); }
    }
  }
  delete root.dataset.focus;
  // Exactly one visible tab stop: the markup names one chip per layout; keep whichever one is showing.
  if (!stops().some((el) => el.getAttribute('tabindex') === '0')) {
    const first = stops().find((el) => el.classList.contains('pc-chip')) || stops()[0];
    if (first) { first.setAttribute('tabindex', '0'); }
  }

  const send = (action) => setTriggerValue('act', JSON.stringify(action) + '|' + Date.now());
  const pad = (n) => String(n).padStart(2, '0');
  const iso = (d) => d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
  const shifted = (text, days) => {
    const d = new Date(text + 'T12:00:00');
    d.setDate(d.getDate() + days);
    return iso(d);
  };
  const clearDrop = () => root.querySelectorAll('.drop, .dragging').forEach(
    (el) => el.classList.remove('drop', 'dragging'));
  const dateOf = (el) => { const h = el.closest('[data-date]'); return h ? h.dataset.date : null; };
  let dragId = null;

  // When a dialog the chip opened goes away, put focus back on that chip.
  const watchDialog = (id) => {
    let seen = false;
    let ticks = 0;
    const timer = setInterval(() => {
      ticks += 1;
      const open = !!document.querySelector('[role="dialog"]');
      if (open) { seen = true; }
      if ((seen && !open) || ticks > 480) {
        clearInterval(timer);
        const back = seen && chipById(id);
        if (back) { focusStop(back); }
      }
    }, 250);
  };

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
  const openChip = (chip) => {
    watchDialog(chip.dataset.id);
    send({ type: 'open', id: chip.dataset.id });
  };
  root.onclick = (event) => {
    const plus = event.target.closest('.pc-pick');
    if (plus) { if (editable) { send({ type: 'pick', id: plus.dataset.id }); } return; }
    const chip = event.target.closest('.pc-chip');
    if (chip) { if (chip.dataset.state !== 'club') { rove(chip); openChip(chip); } return; }
    const day = event.target.closest('.pc-day[data-date]');
    if (day && editable && !day.classList.contains('out')) { send({ type: 'add', date: day.dataset.date }); }
  };

  // Arrow keys move focus; Alt or Shift + arrow moves the event; Enter opens or adds; "+" adds a suggestion.
  const neighbour = (el, step) => {
    const from = dateOf(el);
    const target = shifted(from, step);
    const holders = Array.from(root.querySelectorAll('.pc-day[data-date]:not(.out), .pc-agenda-day[data-date]'))
      .filter(visible);
    let holder = holders.find((h) => h.dataset.date === target);
    if (!holder) {
      const beyond = holders.filter((h) => (step > 0 ? h.dataset.date > from : h.dataset.date < from));
      beyond.sort((a, b) => (a.dataset.date < b.dataset.date ? -1 : 1) * (step > 0 ? 1 : -1));
      holder = beyond[0];
    }
    if (!holder) { return null; }
    const kids = Array.from(holder.querySelectorAll('.pc-chip'));
    if (el.classList.contains('pc-chip') && kids.length) {
      const own = Array.from(el.closest('[data-date]').querySelectorAll('.pc-chip')).indexOf(el);
      return kids[Math.min(Math.max(own, 0), kids.length - 1)];
    }
    return holder.classList.contains('pc-day') ? holder : (kids[0] || null);
  };
  root.onkeydown = (event) => {
    const el = event.target;
    const isChip = el.classList && el.classList.contains('pc-chip');
    const isDay = el.classList && el.classList.contains('pc-day');
    if (!isChip && !isDay) { return; }
    const key = event.key;
    if (key === 'Enter' || key === ' ') {
      event.preventDefault();
      if (isChip && el.dataset.state !== 'club') { openChip(el); }
      else if (isDay && editable) { send({ type: 'add', date: el.dataset.date }); }
      return;
    }
    if (isChip && editable && (key === '+' || key === '=') && el.dataset.state.indexOf('suggested') === 0) {
      event.preventDefault();
      send({ type: 'pick', id: el.dataset.id });
      return;
    }
    if (key === 'Home' || key === 'End') {
      event.preventDefault();
      const all = stops();
      focusStop(key === 'Home' ? all[0] : all[all.length - 1]);
      return;
    }
    const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 }[key];
    if (!step) { return; }
    event.preventDefault();
    if (event.altKey || event.shiftKey) {
      if (isChip && editable && el.dataset.state !== 'club') {
        root.dataset.focus = el.dataset.id;
        send({ type: 'move', id: el.dataset.id, date: shifted(dateOf(el), step) });
      }
      return;
    }
    if (Math.abs(step) === 1) {
      const all = stops();
      focusStop(all[Math.min(Math.max(all.indexOf(el) + step, 0), all.length - 1)]);
    } else {
      focusStop(neighbour(el, step));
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
.pc-day[data-we] .pc-chip.is-club, .pc-day[data-we] .pc-chip.is-suggested,
.pc-day[data-we] .pc-chip.is-suggested_over_budget {{ background:{t.CARD}; }}
.pc-day[data-we][data-empty] {{ border-color:transparent; }}
.pc-day.out {{ background:transparent; box-shadow:none; border:1px dashed {t.GRID}; min-height:72px; }}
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
.pc-meta {{ display:block; color:{t.INK_SOFT}; font-size:.68rem; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
.pc-dot {{ display:inline-block; width:8px; height:8px; border-radius:50%; background:{t.WARNING}; margin-right:4px; }}
.pc-chip.is-planned {{ background:{t.SUBTLE}; background:color-mix(in srgb, var(--c) 16%, {t.CARD}); cursor:grab; }}
/* A ghost is not planned yet: dashed, italic, full-strength muted ink (no opacity), and the only accent is its +. */
.pc-chip.is-suggested, .pc-chip.is-suggested_over_budget {{ background:{t.SUBTLE}; border:1.5px dashed {t.INK_SOFT};
  border-left-width:3px; color:{t.INK_SOFT}; cursor:grab; padding-right:32px; min-height:30px; }}
.pc-chip.is-suggested b, .pc-chip.is-suggested_over_budget b {{ font-style:italic; }}
.pc-chip.is-suggested_over_budget {{ border-style:dotted; border-color:{t.WARNING}; border-width:1.5px; border-left-width:3px; }}
.pc-chip.is-suggested_over_budget .pc-meta {{ white-space:normal; }}
.pc-chip.is-club {{ background:{t.SUBTLE}; color:{t.INK_SOFT}; font-size:.7rem; border-left-color:{t.INK_MUTE}; cursor:default; }}
.pc-chip.is-club b {{ font-weight:500; }}
.pc-chip.dragging {{ opacity:.35; }}
.pc-chip:focus-visible, .pc-pick:focus-visible, .pc-day:focus-visible {{ outline:2px solid {t.ACCENT}; outline-offset:-2px; }}
.pc-pick {{ position:absolute; top:2px; right:2px; width:24px; height:24px; border-radius:12px; padding:0;
  border:1.5px solid {t.ACCENT}; background:transparent; color:{t.ACCENT_DIM}; font-size:1rem; font-weight:600;
  line-height:20px; cursor:pointer; }}
.pc-pick:hover, .pc-pick:focus-visible, .pc-chip:focus-visible .pc-pick {{ background:{t.ACCENT}; color:{t.ON_INK}; }}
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
.pc-agenda .pc-chip.is-suggested, .pc-agenda .pc-chip.is-suggested_over_budget {{ padding-right:36px; min-height:36px; }}
.pc-agenda .pc-meta {{ font-size:.75rem; }}
.pc-agenda-empty {{ color:{t.INK_MUTE}; font-size:.85rem; padding:4px 2px; }}
@media (prefers-reduced-motion: reduce) {{ .pc-day {{ transition:none; }} }}
/* The Calendar | Suggestions switch only exists on a narrow pane; wide, both columns show. */
[class*="st-key-event_plan_viewpick"] {{ display:none; }}
/* Narrow pane (about 1100px and below): the sidebar drops under the calendar instead of squeezing it,
   and a switch shows one of the two so the suggestions are not screens down. */
@media (max-width: 1100px) {{
  [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .ais-plan-split) {{ flex-wrap:wrap; }}
  [data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .ais-plan-split) > [data-testid="stColumn"] {{
    flex:1 1 100% !important; width:100% !important; min-width:100% !important; }}
  [class*="st-key-event_plan_viewpick"] {{ display:block; }}
  :root:has(.ais-plan-view[data-view="calendar"]) [data-testid="stColumn"]:has([class*="st-key-event_plan_side"]),
  :root:has(.ais-plan-view[data-view="suggestions"]) [data-testid="stColumn"]:has([class*="st-key-event_plan_main"]) {{
    display:none !important; }}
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
    """A one-line key to the chip styles, in this session's colours (nothing faded: borders carry the meaning)."""
    t = theme.tokens()
    swatch = "display:inline-block;width:22px;height:10px;border-radius:3px;margin-right:5px;vertical-align:middle;"
    items = [
        ("Planned", f"{swatch}background:{t.ACCENT};"),
        ("Suggested, not planned yet", f"{swatch}background:{t.SUBTLE};border:1.5px dashed {t.INK_SOFT};box-sizing:border-box;"),
        ("Over budget", f"{swatch}background:{t.SUBTLE};border:1.5px dotted {t.WARNING};box-sizing:border-box;"),
        ("Club calendar", f"{swatch}background:{t.SUBTLE};border-left:3px solid {t.INK_MUTE};box-sizing:border-box;"),
        ("No cost yet", "display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:5px;"
                        f"background:{t.WARNING};"),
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


_LEAD = {PLANNED: "Planned", SUGGESTED: "Suggested", SUGGESTED_OVER: "Suggested, over budget",
         CLUB: "Club calendar (read only)"}


def _day_name(day: date) -> str:
    return f"{day:%A}, {day:%B} {day.day}"


def _chip_label(item: CalendarItem, state: str, *, editable: bool) -> str:
    """The chip's accessible name: its state first, then what and when, then what the keys do."""
    short = f"{item.date:%a %b} {item.date.day}"
    bits = [item.title, short]
    detail = (item.detail or item.meta or "").strip()
    if detail:
        bits.append(detail)
    keys = {
        PLANNED: " Enter to edit. Alt plus arrow keys move it." if editable else " Enter to view.",
        SUGGESTED: " Enter to edit, plus adds it." if editable else " Enter to view.",
        SUGGESTED_OVER: " Enter to edit, plus adds it." if editable else " Enter to view.",
        CLUB: "",
    }[state]
    return f"{_LEAD[state]}: {', '.join(bits)}.{keys}"


def _chip_html(item: CalendarItem, *, editable: bool, tabstop: bool = False) -> str:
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
        'role="button"',
        f'aria-label="{escape(_chip_label(item, state, editable=editable), quote=True)}"',
        f'tabindex="{0 if tabstop else -1}"',
    ]
    if state == CLUB:
        attrs.append('aria-disabled="true"')
    if draggable:
        attrs += ['draggable="true"', 'aria-roledescription="draggable event"']
    plus = ""
    if state in (SUGGESTED, SUGGESTED_OVER) and editable:
        plus = (f'<button type="button" class="pc-pick" data-id="{escape(item.id, quote=True)}" tabindex="-1" '
                f'title="Add to plan" aria-label="Add {escape(item.title, quote=True)} to the plan">+</button>')
    dot = '<span class="pc-dot" aria-hidden="true"></span>' if item.warn else ""
    meta = (dot + escape(item.meta)) if item.meta else "&nbsp;"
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

    # Roving tabindex: exactly one chip per layout is a tab stop (else the first day); the arrows do the rest.
    in_month = [d for d in sorted(by_day) if d.year == month.year and d.month == month.month]
    stop_id = by_day[in_month[0]][0].id if in_month else None
    cells = [f'<div class="pc-dow" aria-hidden="true">{name}</div>'
             for name in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")]
    day_stop_given = False
    for week in calendar.Calendar().monthdatescalendar(month.year, month.month):
        for day in week:
            inside = day.month == month.month
            chips = "".join(_chip_html(i, editable=editable, tabstop=(i.id == stop_id))
                            for i in by_day.get(day, [])) if inside else ""
            classes = "pc-day" + ("" if inside else " out") + (" today" if day == today else "")
            flags = (" data-we" if day.weekday() >= 5 else "") + (" data-empty" if inside and not chips else "")
            number = day.day if inside else ""
            if inside:
                name = _day_name(day) + (", today" if day == today else "")
                stop = stop_id is None and not day_stop_given
                day_stop_given = day_stop_given or stop
                access = f' role="group" aria-label="{escape(name, quote=True)}" tabindex="{0 if stop else -1}"'
            else:
                access = ' aria-hidden="true"'
            cells.append(f'<div class="{classes}" data-date="{day.isoformat()}"{flags}{access}>'
                         f'<span class="pc-num">{number}</span>{chips}</div>')

    if in_month:
        rows = []
        for n, day in enumerate(in_month):
            name = _day_name(day) + (", today" if day == today else "")
            chips = "".join(_chip_html(i, editable=editable, tabstop=(n == 0 and k == 0))
                            for k, i in enumerate(by_day[day]))
            rows.append(
                f'<div class="pc-agenda-day{" today" if day == today else ""}" data-date="{day.isoformat()}" '
                f'role="group" aria-label="{escape(name, quote=True)}">'
                f'<div class="pc-agenda-date" aria-hidden="true"><span>{day:%a}</span><b>{day.day}</b></div>'
                f'<div class="pc-agenda-items">{chips}</div></div>'
            )
        agenda = f'<div class="pc-agenda">{"".join(rows)}</div>'
    else:
        agenda = '<div class="pc-agenda"><div class="pc-agenda-empty">Nothing on this month.</div></div>'
    label = f"{month:%B %Y} calendar" + (
        ": drag a chip to move it, or use the arrow keys to move between days and Alt plus arrow to move an event"
        if editable else "")
    return (
        css()
        + f'<div class="pc-wrap{" pc-editable" if editable else ""}" role="group" '
        + f'aria-label="{escape(label, quote=True)}">'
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
    announce: str = "",
) -> CalendarEvent | None:
    """
    Draw the month and return what the person did this run, if anything.

    `month` is the month to start on (a later run keeps whichever month they
    navigated to); `min_month`/`max_month` stop the arrows at the semester's
    edges. Returns None when nothing new happened: a stamp that was already
    answered (a rerun hands the same trigger back) is dropped. A read-only
    calendar (`editable=False`) only ever returns "open". `announce` is spoken once by the
    component's live region (a move's result, an undo).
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
        result = _component(data={"html": markup, "editable": editable, "announce": announce}, key=f"{key}_c",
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
