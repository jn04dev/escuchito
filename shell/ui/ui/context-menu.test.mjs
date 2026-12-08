import test from 'node:test';
import assert from 'node:assert/strict';
import { createDocument, FakeEvent, keydown } from '../testing/fake-dom.js';
import { createLayers } from './layers.js';
import { openContextMenu } from './context-menu.js';

function setup({
  x = 120,
  y = 140,
  viewport = { width: 800, height: 600 },
  items = [
    { id: 'open', label: 'Open' },
    { id: 'delete', label: 'Delete', icon: 'trash', kind: 'danger' },
  ],
} = {}) {
  const doc = createDocument();
  doc.defaultView = {
    innerWidth: viewport.width,
    innerHeight: viewport.height,
    listeners: new Map(),
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const list = this.listeners.get(type) ?? [];
      const at = list.indexOf(fn);
      if (at >= 0) list.splice(at, 1);
    },
    dispatchEvent(ev) {
      for (const fn of [...(this.listeners.get(ev.type) ?? [])]) fn(ev);
    },
  };
  const opener = doc.createElement('button');
  const host = doc.createElement('div');
  const elsewhere = doc.createElement('p');
  doc.body.append(opener, host, elsewhere);
  opener.focus();
  const layers = createLayers();
  const chosen = [];
  const menu = openContextMenu({
    doc, layers, host, x, y,
    label: 'Recording actions',
    items,
    returnFocus: opener,
    onSelect: id => chosen.push(id),
  });
  const entries = () => [...host.querySelectorAll('.menu-item')];
  return { doc, opener, host, elsewhere, layers, chosen, menu, entries };
}

test('a context menu opens at the pointer, focuses the first enabled item, and closes on Escape restoring focus', () => {
  const { doc, opener, host, entries, layers, chosen } = setup();
  const menu = host.querySelector('[role="menu"]');
  assert.equal(menu.getAttribute('aria-label'), 'Recording actions');
  assert.equal(menu.style.left, '120px');
  assert.equal(menu.style.top, '140px');
  assert.equal(menu.style.transformOrigin, 'left top');
  assert.equal(doc.activeElement, entries()[0]);
  assert.ok(entries()[1].classList.contains('menu-item-danger'));
  assert.equal(layers.size(), 1);

  assert.equal(layers.closeTop(), true);
  assert.deepEqual(chosen, []);
  assert.equal(host.querySelector('[role="menu"]'), null);
  assert.equal(doc.activeElement, opener);
  assert.equal(layers.size(), 0);
});

test('a context menu clamps and flips inside the viewport near the right and bottom edges', () => {
  const { host } = setup({ x: 790, y: 590, viewport: { width: 800, height: 600 } });
  const menu = host.querySelector('[role="menu"]');
  const left = parseInt(menu.style.left, 10);
  const top = parseInt(menu.style.top, 10);
  assert.ok(left >= 8 && left + 200 <= 792, `left clamped: ${left}`);
  assert.ok(top >= 8 && top + 82 <= 592, `top clamped: ${top}`);
  assert.equal(menu.style.transformOrigin, 'right bottom');
});

test('keyboard navigation skips disabled items and clicking a disabled item does nothing', () => {
  const { doc, entries, chosen, menu } = setup({
    items: [
      { id: 'open', label: 'Open' },
      { id: 'delete', label: 'Delete', icon: 'trash', kind: 'danger', disabled: true, title: 'In progress' },
      { id: 'extra', label: 'Extra' },
    ],
  });
  const [openBtn, deleteBtn, extraBtn] = entries();
  assert.equal(deleteBtn.disabled, true);
  deleteBtn.click();
  assert.deepEqual(chosen, []);
  assert.equal(menu.isOpen(), true);

  keydown(openBtn, 'ArrowDown');
  assert.equal(doc.activeElement, extraBtn);
  keydown(extraBtn, 'ArrowUp');
  assert.equal(doc.activeElement, openBtn);
  keydown(openBtn, 'End');
  assert.equal(doc.activeElement, extraBtn);
  keydown(extraBtn, 'Home');
  assert.equal(doc.activeElement, openBtn);
});

test('choosing an item acts once and closes; outside click, scroll and window blur dismiss it', () => {
  const one = setup();
  one.entries()[1].click();
  assert.deepEqual(one.chosen, ['delete']);
  assert.equal(one.menu.isOpen(), false);

  const two = setup();
  two.elsewhere.dispatchEvent(new FakeEvent('pointerdown', { bubbles: true }));
  assert.equal(two.menu.isOpen(), false);
  assert.deepEqual(two.chosen, []);

  const three = setup();
  three.elsewhere.dispatchEvent(new FakeEvent('scroll', { bubbles: true }));
  assert.equal(three.menu.isOpen(), false);

  const four = setup();
  four.doc.defaultView.dispatchEvent(new FakeEvent('blur'));
  assert.equal(four.menu.isOpen(), false);
});
