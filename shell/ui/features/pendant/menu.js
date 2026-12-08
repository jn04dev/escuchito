// A menu that stays in the window. The shell's menus open below their button (ui/popover.js);
// the pendant's buttons sit at the window's foot, where a menu below would open past the
// window's edge, so a menu that does not fit below opens above its button instead; and they
// align a menu's right edge with its button's, made for the top bar, so a menu that would
// start past the window's left edge starts at its button's left edge.
const MARGIN = 8;

export function openMenu(app, options) {
  const menu = app.menu(options);
  const view = app.doc.defaultView;
  if (!view) return menu;
  const box = menu.element.getBoundingClientRect();
  const anchor = options.anchor.getBoundingClientRect();
  if (box.bottom > view.innerHeight - MARGIN) menu.element.style.top = `${Math.max(MARGIN, Math.round(anchor.top - box.height - 6))}px`;
  if (box.left < MARGIN) Object.assign(menu.element.style, { left: `${Math.round(anchor.left)}px`, right: 'auto' });
  return menu;
}
