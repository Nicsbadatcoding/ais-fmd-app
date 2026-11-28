"""
The charge map: charges on the left, events on the right, a line between each
charge and the event it paid for (2026-11-27).

`domain/charge_links.build` makes the model; this draws it. Like the Events
calendar (`ui/clickable.py`) it is an inline component (`st.components.v2`, no
iframe, so the app's fonts and theme apply) and it reports clicks back to
Python as stamped triggers, each answered once.

Layout. One band per week ("Week of Sep 8"). Inside a band the charge boxes
sit on the left in date order and the event cards on the right; an SVG layer
over the whole map holds the connection lines. The lines are drawn in the
browser after layout (a box's position is only known there) and redrawn when
the map resizes or scrolls:

    solid line    a person confirmed the link
    dashed line   the rules inferred it; nobody has checked
    dotted ghost  a suggestion; nothing is stored

A charge box is drawn the same way: solid border confirmed, dashed inferred,
dotted and faint suggested, plain unlinked. Its chip is coloured by the
committee line it is booked to (the app's own categorization).

Hovering a charge or an event lights its lines and its partners. On a narrow
screen the lines would be unreadable, so CSS swaps the map for a list: each
event with its charges under it, then the charges with no event.

What Python hears (`render` returns it, once per click):

    select:<charge id>                 a charge box was clicked
    event:<event id>                   an event card was clicked
    drop:<charge id>:<event id>        a charge box was dragged onto an event card

Whether a drag is allowed is decided by Python from who is signed in: the map
only offers `draggable` charges and `droppable` events; the page checks again
before it writes anything.

Colours are the session's tokens, read when the map is drawn (never at import),
so dark mode follows the Streamlit theme.
"""

from __future__ import annotations

import re
from datetime import date
from html import escape

import streamlit as st

from ..domain import charge_links as cl
from . import committee_charts, theme

_JS = """
export default function (component) {
  const { data, parentElement, setTriggerValue } = component;
  let root = parentElement.querySelector(':scope > .ais-chargemap');
  if (!root) {
    root = document.createElement('div');
    root.className = 'ais-chargemap';
    parentElement.appendChild(root);
  }
  if (root.dataset.html !== data) {
    root.innerHTML = data;
    root.dataset.html = data;
  }
  const NS = 'http://www.w3.org/2000/svg';
  const map = root.querySelector('.cm');
  const send = (value) => setTriggerValue('picked', value + '|' + Date.now());

  const draw = () => {
    if (!map) return;
    const svg = map.querySelector('svg.cm-lines');
    if (!svg) return;
    svg.replaceChildren();
    if (!map.offsetParent) return;                 // hidden (narrow screen): nothing to draw
    const base = map.getBoundingClientRect();
    svg.setAttribute('width', map.scrollWidth);
    svg.setAttribute('height', map.scrollHeight);
    map.querySelectorAll('.cm-charge[data-event]').forEach((charge) => {
      const event = map.querySelector('.cm-event[data-event="' + charge.dataset.event + '"]');
      if (!event) return;
      const a = charge.getBoundingClientRect(), b = event.getBoundingClientRect();
      const x1 = a.right - base.left, y1 = a.top + a.height / 2 - base.top;
      const x2 = b.left - base.left, y2 = b.top + Math.min(b.height / 2, 28) - base.top;
      const mid = (x1 + x2) / 2;
      const path = document.createElementNS(NS, 'path');
      path.setAttribute('d', 'M' + x1 + ' ' + y1 + ' C' + mid + ' ' + y1 + ',' + mid + ' ' + y2 + ',' + x2 + ' ' + y2);
      path.setAttribute('class', 'cm-line ' + charge.dataset.state);
      const conf = parseFloat(charge.dataset.conf);
      if (!isNaN(conf)) path.style.opacity = String(Math.max(0.3, Math.min(1, 0.25 + conf * 0.9)));
      path.dataset.charge = charge.dataset.charge;
      path.dataset.event = charge.dataset.event;
      svg.appendChild(path);
    });
    highlight(map.querySelector('.cm-charge.sel'), true);
  };

  // Lines and partners for what is hovered (or the selected charge).
  const highlight = (item, keep) => {
    map.classList.remove('has-hl');
    map.querySelectorAll('.hl').forEach((el) => el.classList.remove('hl'));
    if (!item) return;
    const isCharge = item.classList.contains('cm-charge');
    const eventId = isCharge ? item.dataset.event : item.dataset.event;
    const chargeId = isCharge ? item.dataset.charge : null;
    map.classList.add('has-hl');
    item.classList.add('hl');
    if (isCharge && eventId) {
      const event = map.querySelector('.cm-event[data-event="' + eventId + '"]');
      if (event) event.classList.add('hl');
    }
    if (!isCharge) {
      map.querySelectorAll('.cm-charge[data-event="' + eventId + '"]').forEach((c) => c.classList.add('hl'));
    }
    map.querySelectorAll('.cm-line').forEach((line) => {
      const hit = isCharge ? line.dataset.charge === chargeId : line.dataset.event === eventId;
      if (hit) line.classList.add('hl');
    });
  };

  if (map) {
    const sel = () => map.querySelector('.cm-charge.sel');
    map.onmouseover = (e) => {
      const item = e.target.closest('.cm-charge, .cm-event');
      if (item && map.contains(item)) highlight(item);
    };
    map.onmouseleave = () => highlight(sel());
    map.onfocusin = map.onmouseover;

    let dragging = null;
    map.ondragstart = (e) => {
      const charge = e.target.closest('.cm-charge[draggable="true"]');
      if (!charge) return;
      dragging = charge.dataset.charge;
      e.dataTransfer.setData('text/plain', dragging);
      e.dataTransfer.effectAllowed = 'move';
      charge.classList.add('dragging');
      map.classList.add('is-dragging');
    };
    map.ondragend = () => {
      dragging = null;
      map.classList.remove('is-dragging');
      map.querySelectorAll('.dragging, .over').forEach((el) => el.classList.remove('dragging', 'over'));
    };
    map.ondragover = (e) => {
      const target = e.target.closest('.cm-event[data-drop]');
      map.querySelectorAll('.over').forEach((el) => { if (el !== target) el.classList.remove('over'); });
      if (target && dragging) { e.preventDefault(); target.classList.add('over'); }
    };
    map.ondrop = (e) => {
      const target = e.target.closest('.cm-event[data-drop]');
      if (!target || !dragging) return;
      e.preventDefault();
      send('drop:' + dragging + ':' + target.dataset.event);
      map.ondragend();
    };
  }

  const pick = (target) => {
    const item = target.closest('[data-pick]');
    if (item && root.contains(item)) send(item.getAttribute('data-pick'));
  };
  root.onclick = (e) => pick(e.target);
  root.onkeydown = (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(e.target); }
  };

  if (map) {
    // After layout, and again whenever the map's size or the page's width changes.
    requestAnimationFrame(draw);
    if (root._cmObserver) root._cmObserver.disconnect();
    if (window.ResizeObserver) {
      root._cmObserver = new ResizeObserver(() => requestAnimationFrame(draw));
      root._cmObserver.observe(map);
    }
    if (root._cmResize) window.removeEventListener('resize', root._cmResize);
    root._cmResize = () => requestAnimationFrame(draw);
    window.addEventListener('resize', root._cmResize);
    map.onscroll = root._cmResize;
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => requestAnimationFrame(draw));
  }
}
"""

try:
    _component = st.components.v2.component("ais_charge_map", js=_JS, isolate_styles=False)
except Exception:  # noqa: BLE001 - very old Streamlit: fall back to plain HTML
    _component = None


# --- Markup ----------------------------------------------------------------------

def _money(amount: float, *, cents: bool = True) -> str:
    return f"${amount:,.2f}" if cents else f"${amount:,.0f}"


def _day(day: date) -> str:
    return f"{day:%b} {day.day}"


STATE_WORDS = {
    cl.CONFIRMED: "Confirmed",
    cl.INFERRED: "Inferred",
    cl.SUGGESTED: "Suggested",
    cl.UNLINKED: "No event",
}


def css() -> str:
    t = theme.tokens()
    return f"""
<style>
.ais-chargemap {{ --ink:{t.INK}; --soft:{t.INK_SOFT}; --mute:{t.INK_MUTE}; --card:{t.CARD}; --subtle:{t.SUBTLE};
  --grid:{t.GRID}; --accent:{t.ACCENT}; --ok:{t.POSITIVE}; --warn:{t.WARNING}; --shadow:{t.SHADOW}; margin-top:.5rem; }}
.cm {{ position:relative; display:flex; flex-direction:column; gap:10px; }}
.cm-lines {{ position:absolute; inset:0; pointer-events:none; overflow:visible; z-index:2; }}
.cm-line {{ fill:none; stroke-width:1.6; transition:opacity .12s ease, stroke-width .12s ease; }}
.cm-line.confirmed {{ stroke:var(--ok); }}
.cm-line.inferred {{ stroke:var(--warn); stroke-dasharray:7 5; }}
.cm-line.suggested {{ stroke:var(--mute); stroke-dasharray:2 5; stroke-linecap:round; opacity:.55; }}
.cm.has-hl .cm-line {{ opacity:.15 !important; }}
.cm.has-hl .cm-line.hl {{ opacity:1 !important; stroke-width:2.8; }}
.cm-charge[data-weak] {{ opacity:.78; }}
.cm-head {{ display:grid; grid-template-columns:minmax(0,1.15fr) minmax(70px,.5fr) minmax(0,1fr); font-size:.72rem;
  color:var(--mute); text-transform:uppercase; letter-spacing:.05em; padding:0 4px; }}
.cm-head span:last-child {{ grid-column:3; }}
.cm-week {{ background:var(--subtle); border-radius:14px; padding:8px 10px 10px; }}
.cm-wk {{ font-size:.8rem; font-weight:600; color:var(--soft); margin-bottom:8px; }}
.cm-wk small {{ font-weight:400; color:var(--mute); margin-left:6px; }}
.cm-row {{ display:grid; grid-template-columns:minmax(0,1.15fr) minmax(70px,.5fr) minmax(0,1fr); align-items:start; }}
.cm-col {{ display:flex; flex-direction:column; gap:8px; min-width:0; }}
.cm-col.events {{ grid-column:3; }}
.cm-none {{ color:var(--mute); font-size:.78rem; padding:8px 10px; border:1px dashed var(--grid); border-radius:10px; }}
.cm-charge, .cm-event, .cm-li {{ background:var(--card); border-radius:10px; padding:7px 9px; box-shadow:var(--shadow);
  border:1.5px solid var(--grid); color:var(--ink); min-width:0; position:relative; z-index:1; min-height:48px; box-sizing:border-box;
  transition:opacity .12s ease, outline-color .12s ease; }}
.cm-charge, .cm-li {{ border-left:4px solid var(--c); cursor:pointer; }}
.cm-charge[draggable="true"] {{ cursor:grab; }}
.cm-charge.confirmed, .cm-li.confirmed {{ border-style:solid; border-color:var(--ok); border-left-color:var(--c); }}
.cm-charge.inferred, .cm-li.inferred {{ border-style:dashed; border-color:var(--warn); border-left-color:var(--c); }}
.cm-charge.suggested, .cm-li.suggested {{ border-style:dotted; border-color:var(--mute); border-left-color:var(--c); opacity:.82; }}
.cm-charge.unlinked, .cm-li.unlinked {{ border-color:var(--grid); border-left-color:var(--c); }}
.cm-charge.sel, .cm-li.sel {{ outline:2px solid var(--accent); outline-offset:1px; }}
.cm-charge.dragging {{ opacity:.45; }}
.cm.has-hl .cm-charge:not(.hl), .cm.has-hl .cm-event:not(.hl) {{ opacity:.5; }}
.cm-charge:focus-visible, .cm-event:focus-visible, .cm-li:focus-visible {{ outline:2px solid var(--accent); outline-offset:1px; }}
.cm-top {{ display:flex; justify-content:space-between; gap:8px; font-size:.86rem; }}
.cm-top b {{ font-weight:600; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
.cm-amt {{ font-variant-numeric:tabular-nums; font-weight:600; white-space:nowrap; }}
.cm-meta {{ display:flex; flex-wrap:wrap; align-items:center; gap:4px 8px; font-size:.72rem; color:var(--mute); margin-top:3px; }}
.cm-chip {{ display:inline-block; max-width:100%; padding:1px 7px; border-radius:999px; font-size:.68rem; font-weight:600;
  color:var(--ink); background:color-mix(in srgb, var(--c) 18%, transparent); border:1px solid color-mix(in srgb, var(--c) 55%, transparent);
  overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
.cm-state {{ font-weight:600; }}
.cm-state.confirmed {{ color:var(--ok); }}
.cm-state.inferred {{ color:var(--warn); }}
.cm-event {{ border-left:4px solid var(--c); border-color:var(--grid); border-left-color:var(--c); cursor:pointer; }}
.cm-event.over {{ outline:2px dashed var(--accent); outline-offset:2px; background:var(--subtle); }}
.cm.is-dragging .cm-event[data-drop] {{ outline:1.5px dashed var(--mute); outline-offset:2px; }}
.cm-event .cm-top b {{ white-space:normal; }}
.cm-totals {{ font-size:.74rem; margin-top:3px; font-variant-numeric:tabular-nums; }}
.cm-totals .ok {{ color:var(--ok); font-weight:600; }}
.cm-totals .warn {{ color:var(--warn); font-weight:600; }}
.cm-totals .mute {{ color:var(--mute); }}
.cm-list {{ display:none; }}
.cm-group {{ background:var(--subtle); border-radius:14px; padding:8px 10px; margin-bottom:10px; display:flex; flex-direction:column; gap:6px; }}
.cm-group > .cm-event {{ cursor:default; }}
@media (max-width: 760px) {{
  .cm {{ display:none; }}
  .cm-list {{ display:block; }}
}}
</style>
"""


def _charge_box(charge: cl.ChargeItem, *, selected: bool, draggable: bool) -> str:
    color = committee_charts.committee_color(charge.color_key)
    word = STATE_WORDS[charge.state]
    if charge.state == cl.INFERRED:
        word = ("Likely " if charge.likely else "Inferred ") + (f"{round(charge.confidence * 100)}%" if charge.confidence is not None else "")
        word = word.strip() if charge.confidence is not None else word + (
            f"· {charge.confidence_label}" if charge.confidence_label else "")
    elif charge.state == cl.SUGGESTED and charge.confidence_label:
        word += f" · {charge.confidence_label}"
    tip = charge.details + (f"\n{charge.reason}" if charge.reason else "")
    attrs = f' data-event="{charge.event_id}"' if charge.event_id is not None and charge.state != cl.UNLINKED else ""
    drag = ' draggable="true"' if draggable else ""
    weak = charge.state == cl.INFERRED and (charge.likely or (charge.confidence is not None and charge.confidence < 0.5))
    conf = f' data-conf="{charge.confidence:.2f}"' if charge.state == cl.INFERRED and charge.confidence is not None else ""
    if weak:
        conf += ' data-weak="1"'
    return (
        f'<div class="cm-charge {charge.state}{" sel" if selected else ""}" data-charge="{charge.id}" '
        f'data-state="{charge.state}"{attrs}{conf} data-pick="select:{charge.id}" role="button" tabindex="0"{drag} '
        f'style="--c:{color}" title="{escape(tip, quote=True)}">'
        f'<div class="cm-top"><b>{escape(charge.label)}</b><span class="cm-amt">{_money(charge.amount)}</span></div>'
        f'<div class="cm-meta"><span>{_day(charge.day)}</span>'
        f'<span class="cm-chip" style="--c:{color}" title="{escape(charge.category, quote=True)}">{escape(charge.category)}</span>'
        f'<span class="cm-state {charge.state}">{escape(word)}</span></div></div>'
    )


def _event_card(event: cl.EventItem, *, droppable: bool, in_list: bool = False) -> str:
    color = committee_charts.committee_color(event.color_key)
    facts = [f"{event.day:%a} {_day(event.day)}"]
    if event.attendance is not None:
        facts.append(f"{event.attendance} came")
    if event.money_visible:
        money = []
        if event.confirmed_total:
            money.append(f'<span class="ok">{_money(event.confirmed_total, cents=False)} confirmed</span>')
        if event.inferred_total:
            money.append(f'<span class="warn">{_money(event.inferred_total, cents=False)} inferred</span>')
        totals = " · ".join(money) or '<span class="mute">No charges yet</span>'
    else:
        totals = f'<span class="mute">Money visible to {escape(event.committee or "its committee")} and the treasurer</span>'
    drop = ' data-drop="1"' if droppable else ""
    pick = "" if in_list else f' data-pick="event:{event.id}" role="button" tabindex="0"'
    return (
        f'<div class="cm-event" data-event="{event.id}"{drop}{pick} style="--c:{color}" '
        f'title="{escape(event.title + (" · " + event.location if event.location else ""), quote=True)}">'
        f'<div class="cm-top"><b>{escape(event.title)}</b></div>'
        f'<div class="cm-meta"><span>{escape(" · ".join(facts))}</span>'
        f'<span class="cm-chip" style="--c:{color}">{escape(event.committee or "No committee")}</span></div>'
        f'<div class="cm-totals">{totals}</div></div>'
    )


def _list_view(model: cl.ViewModel, selected: int | None, droppable: set[int]) -> str:
    """The narrow-screen layout: every event with its charges under it, then the charges on no event."""
    by_event: dict[int, list[cl.ChargeItem]] = {}
    loose: list[cl.ChargeItem] = []
    for charge in sorted(model.charges.values(), key=lambda c: (c.day, c.id)):
        if charge.event_id is not None and charge.state != cl.UNLINKED and charge.event_id in model.events:
            by_event.setdefault(charge.event_id, []).append(charge)
        else:
            loose.append(charge)

    def row(charge: cl.ChargeItem) -> str:
        color = committee_charts.committee_color(charge.color_key)
        word = STATE_WORDS[charge.state]
        return (
            f'<div class="cm-li {charge.state}{" sel" if charge.id == selected else ""}" data-pick="select:{charge.id}" '
            f'role="button" tabindex="0" style="--c:{color}"><div class="cm-top"><b>{escape(charge.label)}</b>'
            f'<span class="cm-amt">{_money(charge.amount)}</span></div><div class="cm-meta"><span>{_day(charge.day)}</span>'
            f'<span class="cm-chip" style="--c:{color}">{escape(charge.category)}</span>'
            f'<span class="cm-state {charge.state}">{word}</span></div></div>'
        )

    groups = []
    for event in sorted(model.events.values(), key=lambda e: (e.day, e.id)):
        body = "".join(row(c) for c in by_event.get(event.id, [])) or '<div class="cm-none">No charges on this event.</div>'
        groups.append(f'<div class="cm-group">{_event_card(event, droppable=False, in_list=True)}{body}</div>')
    if loose:
        groups.append(
            f'<div class="cm-group"><div class="cm-wk">Not on an event<small>{len(loose)}</small></div>'
            + "".join(row(c) for c in loose) + "</div>"
        )
    return f'<div class="cm-list">{"".join(groups) or "<div class=cm-none>Nothing in this range.</div>"}</div>'


def markup(
    model: cl.ViewModel,
    *,
    selected: int | None = None,
    draggable: set[int] | None = None,
    droppable: set[int] | None = None,
) -> str:
    """
    The map as HTML. `draggable` are the charge ids this viewer may drag,
    `droppable` the event ids they may drop one on; both default to none
    (read-only). Pure: no Streamlit, so tests read it directly.
    """
    draggable, droppable = draggable or set(), droppable or set()
    if not model.charges and not model.events:
        return css() + '<div class="ais-chargemap-empty cm-none">No charges or events in this range.</div>'
    bands = []
    for week in model.weeks:
        if not week.charge_ids and not week.event_ids:
            bands.append(f'<div class="cm-week"><div class="cm-wk">{escape(week.label)}<small>nothing this week</small></div></div>')
            continue
        left = "".join(
            _charge_box(model.charges[i], selected=i == selected, draggable=i in draggable) for i in week.charge_ids
        ) or '<div class="cm-none">No charges.</div>'
        right = "".join(
            _event_card(model.events[i], droppable=i in droppable) for i in week.event_ids
        ) or '<div class="cm-none">No events.</div>'
        bands.append(
            f'<div class="cm-week" data-week="{week.start.isoformat()}"><div class="cm-wk">{escape(week.label)}'
            f'<small>{len(week.charge_ids)} charge(s) · {len(week.event_ids)} event(s)</small></div>'
            f'<div class="cm-row"><div class="cm-col charges">{left}</div><div class="cm-col events">{right}</div></div></div>'
        )
    return (
        css()
        + '<div class="cm"><svg class="cm-lines" aria-hidden="true"></svg>'
        + '<div class="cm-head"><span>Charges</span><span></span><span>Events</span></div>'
        + "".join(bands) + "</div>"
        + _list_view(model, selected, droppable)
    )


# --- Triggers --------------------------------------------------------------------

_TRIGGER = re.compile(r"^(select|event|drop):(\d+)(?::(\d+))?$")


def parse_trigger(value: str | None) -> tuple[str, int, int | None] | None:
    """'select:12' -> ('select', 12, None); 'drop:12:5' -> ('drop', 12, 5); anything else -> None."""
    match = _TRIGGER.match(str(value or "").strip())
    if not match:
        return None
    kind, first, second = match.groups()
    if (kind == "drop") != (second is not None):
        return None
    return kind, int(first), None if second is None else int(second)


def render(
    model: cl.ViewModel,
    *,
    key: str,
    selected: int | None = None,
    draggable: set[int] | None = None,
    droppable: set[int] | None = None,
) -> tuple[str, int, int | None] | None:
    """Draw the map; return the (kind, id, second id) the person triggered this run, once, or None."""
    body = markup(model, selected=selected, draggable=draggable, droppable=droppable)
    if _component is None:
        st.html(body)
        return None
    try:
        result = _component(data=body, key=key, on_picked_change=lambda: None)
    except Exception:  # noqa: BLE001 - e.g. a test runner without components
        st.html(body)
        return None
    picked = getattr(result, "picked", None)
    if picked in (None, ""):
        return None
    seen_key = f"_chargemap_seen_{key}"
    if st.session_state.get(seen_key) == picked:
        return None
    st.session_state[seen_key] = picked
    return parse_trigger(str(picked).rsplit("|", 1)[0])
