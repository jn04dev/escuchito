// Keeping the keyboard's place across a redraw (UI-15). A view draws by replacing its elements,
// which takes the focused control away with them. Each control that can be drawn again carries
// a stable `data-focus-key` (`clip:<speakerId>`, `name:<speakerId>`, `actions:<speakerId>`,
// `dismiss:<speakerId>`, `open:<speakerId>`, `person:<personId>`, `retry`, `more`, `all`):
// after the draw the keyboard goes back to the control of the same key, else to the place the
// view's `fallback()` names. Nothing moves when the keyboard was not inside the view.

// Focus is lost when it has fallen to the page's body or left the document.
export const lost = doc => !doc.activeElement || doc.activeElement === doc.body || !doc.contains(doc.activeElement);

// The first control of `element` that can take the keyboard.
export const firstControl = element => [...(element?.querySelectorAll('button, input') ?? [])].find(control => !control.disabled) ?? null;

export function keepFocus(doc, container, draw, fallback) {
  const was = doc.activeElement;
  const inside = !!was && was !== doc.body && container.contains(was);
  const key = inside ? was.dataset?.focusKey ?? null : null;
  draw();
  if (!inside || !lost(doc)) return;
  const again = key ? container.querySelector(`[data-focus-key="${key}"]`) : null;
  (again ?? fallback())?.focus();
}
