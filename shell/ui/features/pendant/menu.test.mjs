// The pendant's menus open above their button when there is no room below it: its buttons sit
// at the window's foot (the first renders showed the source menu past the window's edge).
import test from 'node:test';
import assert from 'node:assert/strict';
import { startPendant } from '../../testing/pendant-window.js';

// A window 600 high, the button near its foot and a menu 80 high: below would end at 646.
function place(w, anchorSelector) {
  w.doc.defaultView = { innerHeight: 600 };
  const anchor = w.find(anchorSelector);
  const proto = Object.getPrototypeOf(anchor);
  const original = proto.getBoundingClientRect;
  proto.getBoundingClientRect = function box() {
    if (this === anchor) return { top: 540, bottom: 560, left: 20, right: 120, width: 100, height: 20 };
    if (this.classList.contains('popover')) {
      const top = parseInt(this.style.top, 10) || 0;
      const left = this.style.left ? parseInt(this.style.left, 10) : 120 - 190;   // the shell aligns right edges
      return { top, bottom: top + 80, left, right: left + 190, width: 190, height: 80 };
    }
    return original.call(this);
  };
  return () => { proto.getBoundingClientRect = original; delete w.doc.defaultView; };
}

for (const [action, name] of [['source', 'the source menu'], ['pendant-menu', 'the card\'s menu']]) {
  test(`${name} opens above its button when it would end past the window's foot`, async t => {
    const w = await startPendant();
    t.after(place(w, `[data-action="${action}"]`));
    await w.press(action);
    assert.equal(w.find('.popover').style.top, '454px');
    assert.equal(w.find('.popover').style.left, '20px', 'and not past the window\'s left edge');
    assert.equal(w.find('.popover').style.right, 'auto');
  });
}

test('a menu with room below opens below, as the shell places it', async t => {
  const w = await startPendant();
  w.doc.defaultView = { innerHeight: 2000 };
  t.after(() => delete w.doc.defaultView);
  await w.press('source');
  assert.equal(w.find('.popover').style.top, '6px');
});
