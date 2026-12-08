// Popover menus: the theme button's menu and the three-dots menu (UI-1), and any small menu a
// feature needs. The menu opens under its button with focus on its chosen entry (or the
// first); Up, Down, Home and End move through the entries; choosing one acts and closes the
// menu; Esc (the top layer) or Tab closes it; a click elsewhere closes it without choosing.
// An entry with `checked` set is a radio entry (one of several, the current one marked).
import { dom } from './dom.js';

const MOVES = Object.freeze({ ArrowDown: 1, ArrowUp: -1 });

export function openMenu({ doc, layers, host, anchor, label, items, onSelect }) {
  const { h, icon } = dom(doc);
  const radio = items.some(item => item.checked !== undefined);
  let open = true;
  let handle = null;

  const entries = items.map(item => h('button', {
    class: 'menu-item', type: 'button', role: radio ? 'menuitemradio' : 'menuitem',
    'aria-checked': radio ? String(!!item.checked) : null, tabindex: '-1', dataset: { id: item.id },
    on: { click: () => { close({ refocus: true }); onSelect(item.id); } },
  }, radio ? h('span', { class: 'menu-check' }, item.checked ? icon('check') : null) : null, h('span', {}, item.label)));

  const menu = h('div', { class: 'popover', role: 'menu', 'aria-label': label, on: { keydown: onKey } }, entries);

  function onKey(event) {
    const at = entries.indexOf(doc.activeElement);
    let to = null;
    if (event.key in MOVES) to = (Math.max(at, 0) + MOVES[event.key] + entries.length) % entries.length;
    else if (event.key === 'Home') to = 0;
    else if (event.key === 'End') to = entries.length - 1;
    else if (event.key === 'Tab') close({ refocus: false });
    if (to === null || !entries.length) return;   // an empty menu has nowhere to move
    event.preventDefault();
    entries[to].focus();
  }

  function onOutside(event) {
    if (!menu.contains(event.target) && !anchor.contains(event.target)) close({ refocus: false });
  }

  function close({ refocus = true } = {}) {
    if (!open) return;
    open = false;
    doc.removeEventListener('click', onOutside);
    handle.release();
    menu.remove();
    anchor.setAttribute('aria-expanded', 'false');
    if (refocus) anchor.focus();
  }

  const rect = anchor.getBoundingClientRect();
  const width = doc.documentElement.clientWidth || 0;
  Object.assign(menu.style, { top: `${Math.round(rect.bottom + 6)}px`, right: `${Math.max(8, Math.round(width - rect.right))}px` });
  host.append(menu);
  anchor.setAttribute('aria-haspopup', 'menu');
  anchor.setAttribute('aria-expanded', 'true');
  handle = layers.open({ close: () => close({ refocus: true }) });
  doc.addEventListener('click', onOutside);
  (entries.find((_, at) => items[at].checked) ?? entries[0])?.focus();

  return { element: menu, close: () => close({ refocus: true }), isOpen: () => open };
}
