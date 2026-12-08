// Toasts: short messages at the foot of the window. News (a copy, a save) is a status message
// that leaves after 4 seconds; an error (a refusal from the core, W33) is an alert that stays
// 8 seconds. Each has a Dismiss button; at most three show at once, the oldest leaving first.
import { dom } from './dom.js';

const LIMIT = 3;
const TIMEOUT = Object.freeze({ info: 4000, error: 8000 });

// `t` is the shell's translator (for Dismiss); `schedule` and `cancel` default to the timers.
export function createToaster({ doc, host, t, schedule = setTimeout, cancel = clearTimeout }) {
  const { h, icon } = dom(doc);
  const shown = [];

  function show(message, { kind = 'info', timeout = TIMEOUT[kind] ?? TIMEOUT.info, action = null } = {}) {
    const entry = { timer: null };
    const dismiss = () => {
      cancel(entry.timer);
      const at = shown.indexOf(entry);
      if (at >= 0) shown.splice(at, 1);
      entry.element.remove();
    };
    const actionButton = action?.label
      ? h('button', { class: 'button toast-action', type: 'button', on: { click: () => { dismiss(); action.onClick?.(); } } }, action.label)
      : null;
    entry.element = h('div', { class: kind === 'error' ? 'toast toast-error' : 'toast', role: kind === 'error' ? 'alert' : 'status' },
      h('span', { class: 'toast-text' }, String(message)),
      actionButton,
      h('button', { class: 'icon-button toast-dismiss', type: 'button', 'aria-label': t('dismiss'), title: t('dismiss'), on: { click: dismiss } }, icon('close')));
    entry.dismiss = dismiss;
    host.append(entry.element);
    shown.push(entry);
    while (shown.length > LIMIT) shown[0].dismiss();
    entry.timer = schedule(dismiss, timeout);
    return { element: entry.element, dismiss };
  }

  return { show, clear: () => [...shown].forEach(entry => entry.dismiss()) };
}
