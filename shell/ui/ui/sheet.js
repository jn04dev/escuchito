// Sheets: a modal dialog over a scrim, for a confirm or a small form (the export sheet, Empty
// Deleted, a removal that asks first). Focus starts on the first field of the body, else on
// the first action (put Cancel first, so a stray Return cancels); Tab and Shift+Tab stay
// inside; Esc (the top layer) and the close button close it; on close, focus returns to where
// it was when the sheet held it (or it had fallen to the page body), and stays where another
// layer took it (a sheet opened from an action). `body` is text, nodes, or a function given `{ h, icon }` that returns nodes.
// `onAction(id)` runs when an action is pressed; answering false keeps the sheet open.
import { dom } from './dom.js';

const FOCUSABLE = 'button, input, select, textarea, a, [tabindex]';
let serial = 0;

export function openSheet({ doc, layers, host, t, title, body, actions = [], onAction = () => {}, onClose = () => {} }) {
  const { h, icon } = dom(doc);
  const returnTo = doc.activeElement;
  const titleId = `sheet-title-${++serial}`;
  let open = true;
  let handle = null;

  const bodyElement = h('div', { class: 'sheet-body' }, typeof body === 'function' ? body({ h, icon }) : body);
  const buttons = actions.map(action => h('button', {
    type: 'button', dataset: { action: action.id },
    class: `button${action.kind ? ` button-${action.kind}` : ''}`,
    on: { click: () => { if (onAction(action.id) !== false) close(action.id); } },
  }, action.label));
  const dialog = h('div', { class: 'sheet', role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': titleId, on: { keydown: trap } },
    h('header', { class: 'sheet-header' },
      h('h2', { id: titleId, class: 'sheet-title' }, title),
      h('button', { type: 'button', class: 'icon-button sheet-close', 'aria-label': t('close'), title: t('close'), on: { click: () => close('close') } }, icon('close'))),
    bodyElement,
    buttons.length ? h('footer', { class: 'sheet-actions' }, buttons) : null);
  const scrim = h('div', { class: 'sheet-scrim' }, dialog);

  // querySelectorAll answers a NodeList, which has no `filter`: make it an Array first.
  const focusable = () => [...dialog.querySelectorAll(FOCUSABLE)]
    .filter(node => !node.disabled && !node.hidden && node.getAttribute('tabindex') !== '-1' && (node.localName !== 'a' || node.hasAttribute('href')));

  function trap(event) {
    if (event.key !== 'Tab') return;
    const all = focusable();
    const first = all[0];
    const last = all[all.length - 1];
    if (event.shiftKey && doc.activeElement === first) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && doc.activeElement === last) { event.preventDefault(); first.focus(); }
  }

  function close(reason) {
    if (!open) return;
    open = false;
    handle.release();
    const active = doc.activeElement;
    const held = !active || active === doc.body || dialog.contains(active);
    scrim.remove();
    if (held && returnTo && doc.contains(returnTo)) returnTo.focus();
    onClose(reason);
  }

  host.append(scrim);
  handle = layers.open({ close: () => close('escape') });
  const field = focusable().find(node => bodyElement.contains(node));
  (field ?? buttons[0] ?? focusable()[0])?.focus();

  return { element: dialog, body: bodyElement, close, isOpen: () => open };
}
