// Several recordings at once (UI-9): the ids selected, and the bar that acts on them.
//
// `createSelection(changed)`: `ids` (a Set), `select(id, on, { range, order })` checks or
// unchecks one, or with `range` every id of `order` (the rows as shown) between the last one
// pressed and this one; `clear()`; `keep(ids)` drops any id no longer shown. `changed()` runs
// after each change.
//
// `renderSelectionBar(selection, actions, view)`: at the foot of a list while anything is
// selected (hidden otherwise): how many, then a button for each action `{ id, label, icon,
// kind, run }` (Recent: Export…, Delete and Clear; Deleted: Restore and Clear).
import { svgIcon } from '../../ui/dom.js';

export function createSelection(changed) {
  let anchor = null;
  const selection = {
    ids: new Set(),
    select(id, on, { range = false, order = [] } = {}) {
      const [from, to] = [order.indexOf(anchor), order.indexOf(id)];
      const ids = range && from >= 0 && to >= 0 ? order.slice(Math.min(from, to), Math.max(from, to) + 1) : [id];
      for (const one of ids) { if (on) selection.ids.add(one); else selection.ids.delete(one); }
      anchor = id;
      changed();
    },
    clear() {
      anchor = null;
      if (!selection.ids.size) return;
      selection.ids = new Set();
      changed();
    },
    keep(shown) {
      const kept = [...selection.ids].filter(id => shown.has(id));
      if (kept.length === selection.ids.size) return;
      selection.ids = new Set(kept);
      changed();
    },
  };
  return selection;
}

export function renderSelectionBar(selection, actions, { h, t, doc }) {
  const count = selection.ids.size;
  return h('div', { class: 'selection-bar', role: 'region', 'aria-label': t('selectionActions'), hidden: count === 0 },
    h('span', { class: 'selection-count', role: 'status' }, count === 1 ? t('selectedOne') : t('selectedMany', { count })),
    h('div', { class: 'selection-actions' }, actions.map(action => h('button', {
      type: 'button', class: `button${action.kind ? ` button-${action.kind}` : ''}`, dataset: { action: action.id, focus: `bar:${action.id}` },
      on: { click: () => action.run([...selection.ids]) },
    }, action.icon ? svgIcon(doc, action.icon) : null, action.label))));
}
