// Pointer-positioned context menus (for right-clicking rows): clamped inside the viewport
// with origin-aware placement, keyboard navigation (Up/Down/Home/End skipping disabled items),
// Escape dismissal via the layers stack (returning focus to the opener), and automatic closure
// on outside pointer/contextmenu events, scroll, resize or window blur.
import { dom } from './dom.js';

const MARGIN = 8;
const MOVES = Object.freeze({ ArrowDown: 1, ArrowUp: -1 });

export function openContextMenu({ doc, layers, host, x = 0, y = 0, label, items, returnFocus = null, onSelect }) {
  const { h, icon } = dom(doc);
  const win = doc.defaultView;
  let open = true;
  let handle = null;

  const entries = items.map(item => h('button', {
    class: `menu-item${item.kind === 'danger' ? ' menu-item-danger' : ''}`,
    type: 'button',
    role: 'menuitem',
    tabindex: '-1',
    disabled: !!item.disabled,
    title: item.title || null,
    dataset: { id: item.id },
    on: {
      click: () => {
        if (item.disabled) return;
        close({ refocus: item.refocus === true });
        onSelect(item.id);
      },
    },
  }, item.icon ? icon(item.icon) : null, h('span', {}, item.label)));

  const menu = h('div', { class: 'popover context-menu', role: 'menu', tabindex: '-1', 'aria-label': label, on: { keydown: onKey } }, entries);
  const enabled = () => entries.filter(entry => !entry.disabled);

  function onKey(event) {
    const active = enabled();
    if (event.key === 'Tab') { close({ refocus: false }); return; }
    if (!active.length) return;
    const at = active.indexOf(doc.activeElement);
    let to = null;
    if (event.key in MOVES) to = at < 0 ? (MOVES[event.key] > 0 ? 0 : active.length - 1) : (at + MOVES[event.key] + active.length) % active.length;
    else if (event.key === 'Home') to = 0;
    else if (event.key === 'End') to = active.length - 1;
    if (to === null) return;
    event.preventDefault();
    active[to].focus();
  }

  function onOutside(event) {
    if (!menu.contains(event.target)) close({ refocus: false });
  }
  function onScroll(event) {
    if (!menu.contains(event.target)) close({ refocus: false });
  }
  function onDismiss() {
    close({ refocus: false });
  }

  function close({ refocus = false } = {}) {
    if (!open) return;
    open = false;
    doc.removeEventListener('pointerdown', onOutside, true);
    doc.removeEventListener('mousedown', onOutside, true);
    doc.removeEventListener('click', onOutside, true);
    doc.removeEventListener('contextmenu', onOutside, true);
    doc.removeEventListener('scroll', onScroll, true);
    win?.removeEventListener?.('resize', onDismiss);
    win?.removeEventListener?.('blur', onDismiss);
    handle?.release();
    menu.remove();
    if (refocus && returnFocus && doc.contains(returnFocus)) returnFocus.focus();
  }

  host.append(menu);
  const measured = menu.getBoundingClientRect?.() ?? { width: 0, height: 0 };
  const menuW = measured.width || 200;
  const menuH = measured.height || Math.max(40, items.length * 36 + 10);
  const vw = win?.innerWidth || doc.documentElement?.clientWidth || 0;
  const vh = win?.innerHeight || doc.documentElement?.clientHeight || 0;

  let left = Math.round(x);
  let top = Math.round(y);
  let flipX = false;
  let flipY = false;

  if (vw > 0) {
    if (left + menuW + MARGIN > vw) {
      left = Math.round(x - menuW);
      flipX = true;
    }
    left = Math.max(MARGIN, Math.min(left, Math.max(MARGIN, vw - menuW - MARGIN)));
  } else {
    left = Math.max(0, left);
  }
  if (vh > 0) {
    if (top + menuH + MARGIN > vh) {
      top = Math.round(y - menuH);
      flipY = true;
    }
    top = Math.max(MARGIN, Math.min(top, Math.max(MARGIN, vh - menuH - MARGIN)));
  } else {
    top = Math.max(0, top);
  }

  Object.assign(menu.style, {
    left: `${left}px`,
    top: `${top}px`,
    transformOrigin: `${flipX ? 'right' : 'left'} ${flipY ? 'bottom' : 'top'}`,
  });

  handle = layers.open({ close: () => close({ refocus: true }) });
  doc.addEventListener('pointerdown', onOutside, true);
  doc.addEventListener('mousedown', onOutside, true);
  doc.addEventListener('click', onOutside, true);
  doc.addEventListener('contextmenu', onOutside, true);
  doc.addEventListener('scroll', onScroll, true);
  win?.addEventListener?.('resize', onDismiss);
  win?.addEventListener?.('blur', onDismiss);
  (enabled()[0] ?? menu).focus();

  return { element: menu, close: opts => close(opts), isOpen: () => open };
}
