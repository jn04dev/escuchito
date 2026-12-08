// The keys of a list of recordings (UI-15), through the shell's routing (core/keys.js): Down and
// Up move through the rows and a search's passages (from the search bar too, which is in no
// region, so its keys come to the library as the shell's fallback); Enter opens the one with
// focus; Space checks the row with focus (on its checkbox, the box's own Space does it); Esc
// clears the selection, then whatever `escape()` clears (the search). A key the list does not
// take is left to the page.
//
// `keepFocus(container, doc, draw)`: the list is drawn anew from what the core says, so the
// control that had focus is found again in the new drawing by its `data-focus` key (each
// control a row draws has one: `open:<id>`, `select:<id>`, `passage:<line>`, ...).

const ITEMS = '.recording-open, .passage';

export function listKeys(app, host, { selection, escape = () => false }) {
  return app.keys.register('library', host, (key, event, { inText }) => {
    const active = app.doc.activeElement;
    const items = [...host.querySelectorAll(ITEMS)];
    const at = items.indexOf(active);
    if (key === 'down' || key === 'up') {
      if (inText && key === 'up') return false;
      const step = key === 'down' ? 1 : -1;
      const next = items[at < 0 ? (step > 0 ? 0 : items.length - 1) : Math.min(items.length - 1, Math.max(0, at + step))];
      if (!next) return false;
      next.focus();
      next.scrollIntoView?.({ block: 'nearest' });
      return true;
    }
    if (key === 'enter') {
      if (at < 0) return false;
      items[at].click();
      return true;
    }
    if (key === 'space') {
      const row = active?.closest?.('.recording');
      if (inText || !row || active.classList?.contains('recording-select')) return false;
      const id = Number(row.dataset.id);
      selection.select(id, !selection.ids.has(id));
      return true;
    }
    if (key === 'escape') {
      if (selection.ids.size) { selection.clear(); return true; }
      return escape() === true;
    }
    return false;
  });
}

export function keepFocus(container, doc, draw) {
  const active = doc.activeElement;
  const inside = active && active !== container && container.contains(active);
  const key = inside ? active.dataset?.focus : null;
  const rows = inside ? [...container.querySelectorAll('.recording')] : [];
  const rowIndex = inside ? rows.indexOf(active.closest?.('.recording')) : -1;
  draw();
  if (!key) return;
  const again = [...container.querySelectorAll('[data-focus]')].find(node => node.dataset.focus === key);
  if (again) {
    if (again !== doc.activeElement) again.focus();
    return;
  }
  if (rowIndex >= 0) {
    const nextRows = [...container.querySelectorAll('.recording')];
    const fallback = nextRows[Math.min(rowIndex, nextRows.length - 1)]?.querySelector('.recording-open');
    if (fallback && fallback !== doc.activeElement) fallback.focus();
  }
}
