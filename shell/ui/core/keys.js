// The keys (UI-15). Cmd+F, Cmd+K and "/" focus search. Esc closes the top layer (a sheet or a
// popover) when one is open; while one is, every other key is left to the layer (its own
// handlers and native controls), so no feature behind it hears Up, Down, Enter or Space, and
// the search keys leave focus in it. Otherwise Up, Down, Enter, Space and Esc go to the
// feature that holds focus: the
// innermost region registered with `register` that contains the focused
// element, or, when focus is in no region and not on a control, the fallback region
// (`setFallback`: the shell sets the reader while it is open, none while a page is shown,
// else the library); a control outside every region (the top bar's buttons, a banner's
// action) keeps its own keys. A region's handler gets the key's name
// ("up", "down", "enter", "space", "escape"), the event, and `{ inText }`; it returns true
// when it acted, and the key's default action is then prevented. A key the region does not
// take is left to the page (a focused button still clicks on Space): it is not passed on to
// an outer region.
//
// Typing is never taken: "/" and Space in a text field type, and in a text area, a select or
// editable text only Esc is routed. Keys with Cmd, Ctrl or Alt (other than the search keys),
// keys a control already took (`defaultPrevented`), and keys mid-composition are left alone.

const ROUTED = Object.freeze({ ArrowUp: 'up', ArrowDown: 'down', Enter: 'enter', ' ': 'space', Escape: 'escape' });
const NOT_TEXT = new Set(['checkbox', 'radio', 'button', 'submit', 'reset', 'range', 'color', 'file', 'image']);
const CONTROL = 'button, a[href], select, [role="menuitem"], [role="button"], [contenteditable]';

// "field": a one-line text input; "area": a text area, a select or editable text; else null.
function textKind(target) {
  if (!target) return null;
  if (target.isContentEditable) return 'area';
  const tag = String(target.tagName ?? '').toUpperCase();
  if (tag === 'TEXTAREA' || tag === 'SELECT') return 'area';
  if (tag === 'INPUT') return NOT_TEXT.has(String(target.type ?? 'text').toLowerCase()) ? null : 'field';
  return null;
}

export function createKeys(env, { focusSearch, closeTopLayer, layerOpen = () => false }) {
  const regions = [];
  let fallback = null;

  function regionFor(target) {
    let best = null;
    for (const region of regions) {
      if (region.element.contains(target) && (!best || best.element.contains(region.element))) best = region;
    }
    if (best) return best;
    if (!fallback || target?.closest?.(CONTROL)) return null;
    return [...regions].reverse().find(region => region.feature === fallback) ?? null;
  }

  function take(event, act) {
    event.preventDefault();
    act();
    return true;
  }

  function handle(event) {
    if (event.defaultPrevented || event.isComposing) return false;
    const { key, metaKey, ctrlKey, altKey, shiftKey } = event;
    const kind = textKind(event.target);
    const searchKey = (metaKey && !ctrlKey && !altKey && !shiftKey && /^[fk]$/i.test(key)) || (key === '/' && !metaKey && !ctrlKey && !altKey && !kind);
    if (searchKey) return layerOpen() ? false : take(event, focusSearch);
    const modified = metaKey || ctrlKey || altKey;
    const name = ROUTED[key];
    if (!name || modified) return false;
    if (name === 'escape' && closeTopLayer()) return take(event, () => {});
    if (layerOpen()) return false;
    if ((kind === 'area' && name !== 'escape') || (kind === 'field' && name === 'space')) return false;
    const region = regionFor(event.target);
    if (!region || region.handler(name, event, { inText: kind !== null }) !== true) return false;
    event.preventDefault();
    return true;
  }

  return {
    handle,
    register(feature, element, handler) {
      const region = { feature, element, handler };
      regions.push(region);
      return () => { const at = regions.indexOf(region); if (at >= 0) regions.splice(at, 1); };
    },
    setFallback(feature) { fallback = feature; },
    start: () => env.document.addEventListener('keydown', handle),
    stop: () => env.document.removeEventListener('keydown', handle),
  };
}
