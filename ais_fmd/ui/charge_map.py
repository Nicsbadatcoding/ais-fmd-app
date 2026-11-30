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
the map resizes or scrolls. Where a line ends on an event card is spread down
the card's left edge, one slot per line, so lines never stack into a ribbon.

One vocabulary for how sure a link is (charge_links.TIER_WORDS), the same on
boxes, the list view, the legend and the dialog. Certainty is carried by line
weight and dash plus a text glyph, never by fading (all >= 3:1 on the band):

    Confirmed         2.2px solid            "✓ Confirmed"
    Strong match      1.8px dashed 6 4       "≈ Strong match"
    Probable          1.6px dashed 4 4       "≈ Probable"
    Weak guess        1.4px dashed 2 5       "? Weak guess" (and a "?" badge on the box)
    Suggestion        1.2px dotted, soft ink "… Suggestion"
    Not on an event   no line

Hovering a charge or an event outlines it and its partners (no dimming). Only a
SELECTED charge dims the rest, after a short delay. On a narrow screen the lines
would be unreadable, so CSS swaps the map for a list: each event with its
charges under it, then the charges with no event.

What Python hears (`render` returns it, once per click):

    select:<charge id>                 a charge box was clicked
    confirm:<charge id>                the box's "✓ Confirm" button
    confirmweek:<yyyymmdd>             a week header's "Confirm this week's strong matches"
    event:<event id>                   an event card was clicked
    drop:<charge id>:<event id>        a charge box was dragged onto an event card

Whether a drag or a confirm is allowed is decided by Python from who is signed
in: the map only offers `draggable` charges, `droppable` events and `confirmable`
charges; the page checks again before it writes anything.

Colours are the session's tokens, read when the map is drawn (never at import),
so dark mode follows the Streamlit theme.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from html import escape

import streamlit as st

from ..domain import charge_links as cl
from . import committee_charts, theme

_JS = """
export default function (component) {
  const { data, parentElement, setTriggerValue } = component;
  const payload = (typeof data === 'string') ? { html: data } : (data || {});
  let root = parentElement.querySelector(':scope > .ais-chargemap');
  if (!root) {
    root = document.createElement('div');
    root.className = 'ais-chargemap';
    parentElement.appendChild(root);
  }
  if (root.dataset.html !== payload.html) {
    root.innerHTML = payload.html || '';
    root.dataset.html = payload.html || '';
  }

  // A persistent polite live region, outside the markup that gets replaced.
  let live = parentElement.querySelector(':scope > .ais-cm-live');
  if (!live) {
    live = document.createElement('div');
    live.className = 'ais-cm-live';
    live.setAttribute('role', 'status');
    live.setAttribute('aria-live', 'polite');
    live.setAttribute('aria-atomic', 'true');
    live.style.cssText = 'position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap;';
    parentElement.appendChild(live);
  }
  if (payload.announce && live.dataset.id !== String(payload.announce_id)) {
    live.dataset.id = String(payload.announce_id);
    live.textContent = '';
    setTimeout(() => { live.textContent = payload.announce; }, 60);
  }

  const NS = 'http://www.w3.org/2000/svg';
  const map = root.querySelector('.cm');
  const send = (value) => setTriggerValue('picked', value + '|' + Date.now());
  const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  const draw = () => {
    if (!map) return;
    const svg = map.querySelector('svg.cm-lines');
    if (!svg) return;
    svg.replaceChildren();
    if (!map.offsetParent) return;                 // hidden (narrow screen): nothing to draw
    const base = map.getBoundingClientRect();
    svg.setAttribute('width', map.scrollWidth);
    svg.setAttribute('height', map.scrollHeight);
    // Group the lines by event so each one gets its own slot down the card's left edge.
    const byEvent = {};
    map.querySelectorAll('.cm-charge[data-event]').forEach((charge) => {
      (byEvent[charge.dataset.event] = byEvent[charge.dataset.event] || []).push(charge);
    });
    Object.keys(byEvent).forEach((eventId) => {
      const event = map.querySelector('.cm-event[data-event="' + eventId + '"]');
      if (!event) return;
      const b = event.getBoundingClientRect();
      const group = byEvent[eventId].sort((p, q) => p.getBoundingClientRect().top - q.getBoundingClientRect().top);
      const n = group.length;
      const room = Math.max(0, b.height - 24);
      const step = n > 1 ? Math.min(14, room / (n - 1)) : 0;
      const first = b.top - base.top + Math.max(12, (b.height - step * (n - 1)) / 2);
      group.forEach((charge, i) => {
        const a = charge.getBoundingClientRect();
        const x1 = a.right - base.left, y1 = a.top + a.height / 2 - base.top;
        const x2 = b.left - base.left, y2 = first + i * step;
        const mid = (x1 + x2) / 2;
        const path = document.createElementNS(NS, 'path');
        path.setAttribute('d', 'M' + x1 + ' ' + y1 + ' C' + mid + ' ' + y1 + ',' + mid + ' ' + y2 + ',' + x2 + ' ' + y2);
        path.setAttribute('class', 'cm-line t-' + charge.dataset.tier);
        path.dataset.charge = charge.dataset.charge;
        path.dataset.event = charge.dataset.event;
        svg.appendChild(path);
      });
    });
    highlight(map.querySelector('.cm-charge.sel'));
  };

  // Outline an item and its partners (and thicken their lines). Plain hover never dims anything.
  const highlight = (item) => {
    if (!map) return;
    map.querySelectorAll('.hl').forEach((el) => el.classList.remove('hl'));
    if (!item) return;
    const isCharge = item.classList.contains('cm-charge');
    const eventId = item.dataset.event;
    const chargeId = isCharge ? item.dataset.charge : null;
    item.classList.add('hl');
    if (isCharge && eventId) {
      const event = map.querySelector('.cm-event[data-event="' + eventId + '"]');
      if (event) event.classList.add('hl');
    }
    if (!isCharge) {
      map.querySelectorAll('.cm-charge[data-event="' + eventId + '"]').forEach((c) => c.classList.add('hl'));
    }
    map.querySelectorAll('.cm-line').forEach((line) => {
      if (isCharge ? line.dataset.charge === chargeId : line.dataset.event === eventId) line.classList.add('hl');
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

    // Only a SELECTED charge dims the rest, and only after a beat (so a quick click doesn't flash).
    if (map.dataset.dim) setTimeout(() => map.classList.add('has-sel'), reduced ? 0 : 80);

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

  // Give focus back to the charge after its dialog closed.
  if (payload.focus) {
    setTimeout(() => {
      const found = root.querySelectorAll('[data-charge="' + payload.focus + '"]');
      for (const el of found) { if (el.offsetParent) { el.focus({ preventScroll: true }); break; } }
    }, 150);
  }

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


# --- Words and numbers -------------------------------------------------------------

def _money(amount: float, *, cents: bool = True) -> str:
    return f"${amount:,.2f}" if cents else f"${amount:,.0f}"


def _day(day: date) -> str:
    return f"{day:%b} {day.day}"


def _dow(day: date) -> str:
    """'Wed Nov 5'. No %-d: Windows' strftime rejects it."""
    return f"{day:%a} {day:%b} {day.day}"


def week_span(start: date) -> str:
    """'Oct 26 – Nov 1' for the week starting `start`."""
    end = start + timedelta(days=6)
    return f"{_day(start)} – {_day(end)}"


def state_text(charge: cl.ChargeItem) -> str:
    """'✓ Confirmed', '≈ Probable', '? Weak guess': a glyph plus the word, so colour is never the only cue."""
    return f"{cl.TIER_GLYPHS[charge.tier]} {charge.word}"


def tooltip(charge: cl.ChargeItem) -> str:
    score = charge.match_score
    text = charge.word + (f" · match score {score:.2f}" if score is not None and charge.tier != cl.T_CONFIRMED else "")
    return text


def aria_label(charge: cl.ChargeItem, event: cl.EventItem | None) -> str:
    where = event.title if event is not None else "an event"
    sentence = {
        cl.T_CONFIRMED: f"Confirmed to {where}.",
        cl.T_STRONG: f"Strong match to {where}.",
        cl.T_PROBABLE: f"Probable match to {where}.",
        cl.T_WEAK: f"Weak guess for {where}.",
        cl.T_SUGGESTION: f"Suggestion: {where}.",
        cl.T_NONE: "Not on an event.",
    }[charge.tier]
    return f"{charge.label}, {_money(charge.amount)}, {_dow(charge.day)}, {charge.category}. {sentence} Press Enter for options."


# --- Stylesheet --------------------------------------------------------------------

def css() -> str:
    t = theme.tokens()
    return f"""
<style>
.ais-chargemap {{ --ink:{t.INK}; --soft:{t.INK_SOFT}; --mute:{t.INK_MUTE}; --card:{t.CARD}; --subtle:{t.SUBTLE};
  --grid:{t.GRID}; --edge:{t.LINE_EDGE}; --accent:{t.ACCENT}; --ok:{t.POSITIVE}; --warn:{t.WARNING}; --shadow:{t.SHADOW}; margin-top:.5rem; }}
.cm {{ position:relative; display:flex; flex-direction:column; gap:10px; }}
.cm-lines {{ position:absolute; inset:0; pointer-events:none; overflow:visible; z-index:2; }}
.cm-line {{ fill:none; stroke-linecap:butt; transition:stroke-width .12s ease; }}
.cm-line.t-confirmed, .cm-key.t-confirmed {{ stroke:var(--ok); stroke-width:2.2; }}
.cm-line.t-strong, .cm-key.t-strong {{ stroke:var(--warn); stroke-width:1.8; stroke-dasharray:6 4; }}
.cm-line.t-probable, .cm-key.t-probable {{ stroke:var(--warn); stroke-width:1.6; stroke-dasharray:4 4; }}
.cm-line.t-weak, .cm-key.t-weak {{ stroke:var(--warn); stroke-width:1.4; stroke-dasharray:2 5; }}
.cm-line.t-suggestion, .cm-key.t-suggestion {{ stroke:var(--soft); stroke-width:1.2; stroke-dasharray:1 4; stroke-linecap:round; }}
.cm-line.hl {{ stroke-width:3.2; }}
.cm.has-sel .cm-charge:not(.hl):not(.sel), .cm.has-sel .cm-event:not(.hl) {{ opacity:.55; }}
.cm.has-sel .cm-line:not(.hl) {{ opacity:.35; }}
.cm-legend {{ display:flex; flex-wrap:wrap; gap:4px 16px; align-items:center; font-size:.76rem; color:var(--soft); margin:0 0 8px; padding:0; list-style:none; }}
.cm-legend li {{ display:inline-flex; align-items:center; gap:6px; }}
.cm-legend svg {{ width:34px; height:8px; flex:none; overflow:visible; }}
.cm-head {{ display:grid; grid-template-columns:minmax(0,1.15fr) minmax(70px,.5fr) minmax(0,1fr); font-size:.72rem;
  color:var(--mute); text-transform:uppercase; letter-spacing:.05em; padding:0 4px; }}
.cm-head span:last-child {{ grid-column:3; }}
.cm-week {{ background:var(--subtle); border-radius:14px; padding:8px 10px 10px; }}
.cm-week.empty {{ padding:6px 10px; }}
.cm-week.empty .cm-wk {{ margin:0; font-weight:400; color:var(--mute); }}
.cm-wk {{ font-size:.8rem; font-weight:600; color:var(--soft); margin-bottom:8px; display:flex; flex-wrap:wrap; align-items:center; gap:4px 8px; }}
.cm-wk small {{ font-weight:400; color:var(--mute); }}
.cm-wk .cm-weekok {{ margin-left:auto; }}
.cm-row {{ display:grid; grid-template-columns:minmax(0,1.15fr) minmax(70px,.5fr) minmax(0,1fr); align-items:start; }}
.cm-col {{ display:flex; flex-direction:column; gap:8px; min-width:0; }}
.cm-col.events {{ grid-column:3; }}
.cm-none {{ color:var(--mute); font-size:.78rem; padding:8px 10px; border:1px dashed var(--edge); border-radius:10px; }}
.cm-charge, .cm-event, .cm-li {{ background:var(--card); border-radius:10px; padding:7px 9px; box-shadow:var(--shadow);
  border:1.5px solid var(--edge); color:var(--ink); min-width:0; position:relative; z-index:1; min-height:48px; box-sizing:border-box;
  transition:outline-color .12s ease; }}
.cm-charge, .cm-li {{ border-left:4px solid var(--c); cursor:pointer; }}
.cm-charge[draggable="true"] {{ cursor:grab; }}
.cm-charge.confirmed, .cm-li.confirmed {{ border-style:solid; border-color:var(--ok); border-left-color:var(--c); }}
.cm-charge.inferred, .cm-li.inferred {{ border-style:dashed; border-color:var(--warn); border-left-color:var(--c); }}
.cm-charge.suggested, .cm-li.suggested {{ border-style:dotted; border-color:var(--soft); border-left-color:var(--c); }}
.cm-charge.unlinked, .cm-li.unlinked {{ border-color:var(--edge); border-left-color:var(--c); }}
.cm-charge.sel, .cm-li.sel {{ outline:2px solid var(--accent); outline-offset:1px; }}
.cm-charge.hl, .cm-event.hl {{ outline:2px solid var(--soft); outline-offset:1px; }}
.cm-charge.sel.hl {{ outline-color:var(--accent); }}
.cm-charge.dragging {{ opacity:.6; }}
.cm-charge:focus-visible, .cm-event:focus-visible, .cm-li:focus-visible {{ outline:2px solid var(--accent); outline-offset:1px; }}
.cm-top {{ display:flex; justify-content:space-between; gap:8px; font-size:.86rem; }}
.cm-top b {{ font-weight:600; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
.cm-amt {{ font-variant-numeric:tabular-nums; font-weight:600; white-space:nowrap; }}
.cm-meta {{ display:flex; flex-wrap:wrap; align-items:center; gap:4px 8px; font-size:.72rem; color:var(--mute); margin-top:3px; }}
.cm-chip {{ display:inline-block; max-width:100%; padding:1px 7px; border-radius:999px; font-size:.68rem; font-weight:600;
  color:var(--ink); background:color-mix(in srgb, var(--c) 18%, transparent); border:1px solid color-mix(in srgb, var(--c) 55%, transparent);
  overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
.cm-state {{ font-weight:600; color:var(--soft); }}
.cm-state.t-confirmed {{ color:var(--ok); }}
.cm-state.t-strong, .cm-state.t-probable, .cm-state.t-weak {{ color:var(--warn); }}
.cm-q {{ position:absolute; top:-8px; right:-6px; width:18px; height:18px; border-radius:50%; background:var(--card); color:var(--warn);
  border:1.5px solid var(--warn); font-size:.7rem; font-weight:700; display:flex; align-items:center; justify-content:center; z-index:3; }}
.cm-note {{ font-size:.72rem; color:var(--soft); margin-top:3px; }}
.cm-ok {{ margin-left:auto; min-height:24px; min-width:24px; padding:0 9px; border-radius:6px; border:1.5px solid var(--ok); background:var(--card);
  color:var(--ok); font:inherit; font-size:.72rem; font-weight:700; cursor:pointer; visibility:hidden; }}
.cm-ok:hover {{ background:var(--ok); color:var(--card); }}
.cm-charge:hover .cm-ok, .cm-charge:focus-within .cm-ok, .cm-li .cm-ok {{ visibility:visible; }}
.cm-ok:focus-visible {{ outline:2px solid var(--accent); outline-offset:1px; }}
.cm-weekok {{ min-height:24px; padding:0 9px; border-radius:6px; border:1.5px solid var(--ok); background:var(--card); color:var(--ok);
  font:inherit; font-size:.72rem; font-weight:700; cursor:pointer; }}
.cm-weekok:hover {{ background:var(--ok); color:var(--card); }}
@media (hover:none) {{ .cm-ok {{ visibility:visible; }} }}
@media (max-width:1023px) {{
  .cm-ok {{ visibility:visible; }}
  .cm-top b {{ white-space:normal; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }}
}}
.cm-event {{ border-left:4px solid var(--c); border-color:var(--edge); border-left-color:var(--c); cursor:pointer; }}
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
.cm-strip {{ margin:.25rem 0 .5rem; }}
.cm-strip .bar {{ display:flex; height:14px; border-radius:7px; overflow:hidden; background:var(--subtle); border:1px solid var(--edge); }}
.cm-strip .bar span {{ display:block; min-width:0; }}
.cm-strip .bar .s-confirmed {{ background:var(--ok); }}
.cm-strip .bar .s-unconfirmed {{ background:var(--warn); }}
.cm-strip .bar .s-suggestion {{ background:var(--soft); }}
.cm-strip .bar .s-none {{ background:var(--edge); }}
.cm-strip ul {{ display:flex; flex-wrap:wrap; gap:4px 18px; list-style:none; margin:6px 0 0; padding:0; font-size:.82rem; color:var(--ink); }}
.cm-strip li b {{ font-variant-numeric:tabular-nums; }}
.cm-strip li i {{ display:inline-block; width:10px; height:10px; border-radius:3px; margin-right:6px; vertical-align:-1px; }}
.cm-strip li small {{ color:var(--mute); }}
@media (max-width: 760px) {{
  .cm {{ display:none; }}
  .cm-list {{ display:block; }}
}}
@media (prefers-reduced-motion: reduce) {{ .ais-chargemap * {{ transition:none !important; }} }}
</style>
"""


# --- Markup ------------------------------------------------------------------------

def _confirm_button(charge: cl.ChargeItem, *, week: bool = False) -> str:
    label = f"Confirm {charge.label}, {_money(charge.amount)}"
    return (f'<button type="button" class="cm-ok" data-pick="confirm:{charge.id}" aria-label="{escape(label, quote=True)}" '
            f'title="Confirm this link">✓ Confirm</button>')


def _charge_box(charge: cl.ChargeItem, event: cl.EventItem | None, *, selected: bool, draggable: bool,
                confirmable: bool, note: str | None) -> str:
    color = committee_charts.committee_color(charge.color_key)
    attrs = f' data-event="{charge.event_id}"' if charge.event_id is not None and charge.state != cl.UNLINKED else ""
    drag = ' draggable="true"' if draggable else ""
    badge = '<span class="cm-q" aria-hidden="true" title="Weak guess">?</span>' if charge.tier == cl.T_WEAK else ""
    ok = _confirm_button(charge) if confirmable and charge.tier in cl.UNCONFIRMED_TIERS else ""
    extra = f'<div class="cm-note">{escape(note)}</div>' if note else ""
    return (
        f'<div class="cm-charge {charge.state}{" sel" if selected else ""}" data-charge="{charge.id}" '
        f'data-state="{charge.state}" data-tier="{charge.tier}"{attrs} data-pick="select:{charge.id}" role="button" tabindex="0" '
        f'aria-pressed="{"true" if selected else "false"}" aria-label="{escape(aria_label(charge, event), quote=True)}"{drag} '
        f'style="--c:{color}" title="{escape(tooltip(charge), quote=True)}">{badge}'
        f'<div class="cm-top"><b>{escape(charge.label)}</b><span class="cm-amt">{_money(charge.amount)}</span></div>'
        f'<div class="cm-meta"><span>{_dow(charge.day)}</span>'
        f'<span class="cm-chip" style="--c:{color}" title="{escape(charge.category, quote=True)}">{escape(charge.category)}</span></div>'
        f'<div class="cm-meta"><span class="cm-state t-{charge.tier}">{escape(state_text(charge))}</span>{ok}</div>{extra}</div>'
    )


def _event_card(event: cl.EventItem, *, droppable: bool, in_list: bool = False) -> str:
    color = committee_charts.committee_color(event.color_key)
    facts = [_dow(event.day)]
    if event.attendance is not None:
        facts.append(f"{event.attendance} came")
    label = f"{event.title}, {_dow(event.day)}, {event.committee or 'no committee'}."
    if event.money_visible:
        money = []
        if event.confirmed_total:
            money.append(f'<span class="ok">{_money(event.confirmed_total, cents=False)} confirmed</span>')
        if event.inferred_total:
            money.append(f'<span class="warn">{_money(event.inferred_total, cents=False)} not yet confirmed</span>')
        totals = " · ".join(money) or '<span class="mute">No charges yet</span>'
        label += (f" {_money(event.confirmed_total or 0, cents=False)} confirmed, "
                  f"{_money(event.inferred_total or 0, cents=False)} not yet confirmed, "
                  f"{cl.plural(event.confirmed_count + event.inferred_count, 'charge')}.")
    else:
        totals = f'<span class="mute">Money visible to {escape(event.committee or "its committee")} and the treasurer</span>'
        label += " Money hidden."
    drop = ' data-drop="1"' if droppable else ""
    event_tip = event.title + (" · " + event.location if event.location else "")
    facts_text = " · ".join(facts)
    pick = "" if in_list else f' data-pick="event:{event.id}" role="button" tabindex="0" aria-label="{escape(label, quote=True)}"'
    return (
        f'<div class="cm-event" data-event="{event.id}"{drop}{pick} style="--c:{color}" '
        f'title="{escape(event_tip, quote=True)}">'
        f'<div class="cm-top"><b>{escape(event.title)}</b></div>'
        f'<div class="cm-meta"><span>{escape(facts_text)}</span>'
        f'<span class="cm-chip" style="--c:{color}">{escape(event.committee or "No committee")}</span></div>'
        f'<div class="cm-totals">{totals}</div></div>'
    )


def legend_markup() -> str:
    """The key: a real sample of each line next to its status word."""
    def sample(tier: str) -> str:
        if tier == cl.T_NONE:
            return '<svg viewBox="0 0 34 8" aria-hidden="true"><text x="12" y="8" font-size="10" fill="currentColor">–</text></svg>'
        return f'<svg viewBox="0 0 34 8" aria-hidden="true"><path class="cm-key t-{tier}" d="M1 4 H33" fill="none"/></svg>'
    items = "".join(
        f'<li>{sample(t)}<span>{escape(cl.TIER_GLYPHS[t])} {escape(cl.TIER_WORDS[t])}</span></li>' for t in cl.TIERS)
    return f'<ul class="cm-legend" aria-label="Line key">{items}</ul>'


def _list_view(model: cl.ViewModel, selected: int | None, droppable: set[int], confirmable: set[int],
               notes: dict[int, str]) -> str:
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
        event = model.events.get(charge.event_id) if charge.event_id is not None else None
        ok = _confirm_button(charge) if charge.id in confirmable and charge.tier in cl.UNCONFIRMED_TIERS else ""
        note = f'<div class="cm-note">{escape(notes[charge.id])}</div>' if charge.id in notes else ""
        return (
            f'<div class="cm-li {charge.state}{" sel" if charge.id == selected else ""}" data-charge="{charge.id}" '
            f'data-pick="select:{charge.id}" role="button" tabindex="0" aria-pressed="{"true" if charge.id == selected else "false"}" '
            f'aria-label="{escape(aria_label(charge, event), quote=True)}" style="--c:{color}" title="{escape(tooltip(charge), quote=True)}">'
            f'<div class="cm-top"><b>{escape(charge.label)}</b><span class="cm-amt">{_money(charge.amount)}</span></div>'
            f'<div class="cm-meta"><span>{_dow(charge.day)}</span>'
            f'<span class="cm-chip" style="--c:{color}">{escape(charge.category)}</span></div>'
            f'<div class="cm-meta"><span class="cm-state t-{charge.tier}">{escape(state_text(charge))}</span>{ok}</div>{note}</div>'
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
    confirmable: set[int] | None = None,
    notes: dict[int, str] | None = None,
    dim_others: bool = False,
) -> str:
    """
    The map as HTML. `draggable` are the charge ids this viewer may drag,
    `droppable` the event ids they may drop one on, `confirmable` the charges
    they may confirm with one click; all default to none (read-only). `notes`
    are one-line extras per charge ("Not this event: ..."). Pure: no
    Streamlit, so tests read it directly.
    """
    draggable, droppable, confirmable, notes = draggable or set(), droppable or set(), confirmable or set(), notes or {}
    if not model.charges and not model.events:
        return css() + '<div class="ais-chargemap-empty cm-none">No charges or events in this range.</div>'
    bands = []
    for week in model.weeks:
        if not week.charge_ids and not week.event_ids:
            bands.append(f'<div class="cm-week empty"><div class="cm-wk">No charges {escape(week_span(week.start))}</div></div>')
            continue
        left = "".join(
            _charge_box(model.charges[i], model.events.get(model.charges[i].event_id), selected=i == selected,
                        draggable=i in draggable, confirmable=i in confirmable, note=notes.get(i))
            for i in week.charge_ids
        ) or '<div class="cm-none">No charges.</div>'
        right = "".join(
            _event_card(model.events[i], droppable=i in droppable) for i in week.event_ids
        ) or '<div class="cm-none">No events.</div>'
        strong = [i for i in cl.week_strong_ids(model, week) if i in confirmable]
        week_ok = (f'<button type="button" class="cm-weekok" data-pick="confirmweek:{week.start:%Y%m%d}">'
                   f"✓ Confirm this week's strong matches ({len(strong)})</button>") if strong else ""
        bands.append(
            f'<div class="cm-week" data-week="{week.start.isoformat()}"><div class="cm-wk">{escape(week.label)}'
            f'<small>{cl.plural(len(week.charge_ids), "charge")} · {cl.plural(len(week.event_ids), "event")}</small>{week_ok}</div>'
            f'<div class="cm-row"><div class="cm-col charges">{left}</div><div class="cm-col events">{right}</div></div></div>'
        )
    dim = ' data-dim="1"' if dim_others and selected is not None else ""
    return (
        css()
        + legend_markup()
        + f'<div class="cm"{dim}><svg class="cm-lines" aria-hidden="true"></svg>'
        + '<div class="cm-head"><span>Charges</span><span></span><span>Events</span></div>'
        + "".join(bands) + "</div>"
        + _list_view(model, selected, droppable, confirmable, notes)
    )


def money_strip(picture: dict[str, tuple[float, int]], month_name: str) -> str:
    """
    The month in dollars as a segmented bar with text labels: Confirmed / Not yet
    confirmed (strong + probable + weak) / Suggestions / Not on an event.
    """
    parts = [("confirmed", "Confirmed"), ("unconfirmed", "Not yet confirmed"), ("suggestion", "Suggestions"), ("none", "Not on an event")]
    total = sum(picture[k][0] for k, _ in parts) or 1.0
    segments = "".join(
        f'<span class="s-{k}" style="width:{picture[k][0] / total * 100:.2f}%"></span>' for k, _ in parts if picture[k][0] > 0)
    var = {"confirmed": "ok", "unconfirmed": "warn", "suggestion": "soft", "none": "edge"}
    labels = "".join(
        f'<li><i class="s-{k}" style="background:var(--{var[k]})"></i>'
        f'{escape(name)} <b>{_money(picture[k][0], cents=False)}</b> <small>({cl.plural(picture[k][1], "charge")})</small></li>'
        for k, name in parts
    )
    summary = "; ".join(f"{name} {_money(picture[k][0], cents=False)}, {cl.plural(picture[k][1], 'charge')}" for k, name in parts)
    return (f'{css()}<div class="ais-chargemap"><div class="cm-strip"><div class="bar" role="img" '
            f'aria-label="{escape(month_name)} charges by status: {escape(summary)}">{segments}</div><ul>{labels}</ul></div></div>')


# --- Triggers --------------------------------------------------------------------

_TRIGGER = re.compile(r"^(select|event|drop|confirm|confirmweek):(\d+)(?::(\d+))?$")


def parse_trigger(value: str | None) -> tuple[str, int, int | None] | None:
    """'select:12' -> ('select', 12, None); 'drop:12:5' -> ('drop', 12, 5); 'confirm:12' -> ('confirm', 12, None); anything else -> None."""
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
    confirmable: set[int] | None = None,
    notes: dict[int, str] | None = None,
    dim_others: bool = False,
    announce: str | None = None,
    focus: int | None = None,
) -> tuple[str, int, int | None] | None:
    """Draw the map; return the (kind, id, second id) the person triggered this run, once, or None."""
    body = markup(model, selected=selected, draggable=draggable, droppable=droppable, confirmable=confirmable,
                  notes=notes, dim_others=dim_others)
    if _component is None:
        st.html(body)
        return None
    data = {"html": body}
    if announce:
        import time
        data.update(announce=announce, announce_id=time.time_ns())
    if focus is not None:
        data["focus"] = str(focus)
    try:
        result = _component(data=data, key=key, on_picked_change=lambda: None)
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
