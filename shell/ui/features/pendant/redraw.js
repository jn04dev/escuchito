// Redrawing a region without losing the keyboard's place. The core pushes `status` whenever
// anything in it changes, so a region is rebuilt often; `redraw` rebuilds it only when what
// it would show changed (its `key`), and gives focus back to the control that had it, found by
// its `data-focus` name, so a push never drops focus from a button (L16 deferred rows 5, 21).
export function createRedraw(host) {
  let drawn = null;
  return function redraw(key, build) {
    if (key === drawn) return false;
    drawn = key;
    const doc = host.ownerDocument;
    const active = doc.activeElement;
    const name = active && host.contains(active) ? active.getAttribute('data-focus') : null;
    host.replaceChildren(...[build()].flat(Infinity).filter(Boolean));
    if (name) {
      const again = [...host.querySelectorAll('[data-focus]')].find(node => node.getAttribute('data-focus') === name);
      if (again && !again.disabled) again.focus();
    }
    return true;
  };
}
