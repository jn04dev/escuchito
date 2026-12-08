import test from 'node:test';
import assert from 'node:assert/strict';
import { createDocument, keydown } from '../testing/fake-dom.js';
import { createLayers } from './layers.js';
import { openMenu } from './popover.js';

function setup(items = [{ id: 'system', label: 'System', checked: false }, { id: 'light', label: 'Light', checked: true }, { id: 'dark', label: 'Dark', checked: false }]) {
  const doc = createDocument();
  const anchor = doc.createElement('button');
  const host = doc.createElement('div');
  const elsewhere = doc.createElement('p');
  doc.body.append(anchor, host, elsewhere);
  anchor.focus();
  const layers = createLayers();
  const chosen = [];
  const menu = openMenu({ doc, layers, host, anchor, label: 'Appearance', items, onSelect: id => chosen.push(id) });
  const entries = () => [...host.querySelectorAll('.menu-item')];
  return { doc, anchor, host, elsewhere, layers, chosen, menu, entries };
}

test('a menu opens labelled, under its button, with focus on the chosen entry', () => {
  const { doc, anchor, host, entries, layers } = setup();
  const menu = host.querySelector('[role="menu"]');
  assert.equal(menu.getAttribute('aria-label'), 'Appearance');
  assert.equal(anchor.getAttribute('aria-expanded'), 'true');
  assert.deepEqual(entries().map(entry => [entry.textContent, entry.getAttribute('role'), entry.getAttribute('aria-checked')]),
    [['System', 'menuitemradio', 'false'], ['Light', 'menuitemradio', 'true'], ['Dark', 'menuitemradio', 'false']]);
  assert.equal(doc.activeElement, entries()[1]);
  assert.equal(layers.size(), 1);
});

test('a menu of plain actions has menu items and starts at the first', () => {
  const { doc, entries } = setup([{ id: 'settings', label: 'Settings' }, { id: 'deleted', label: 'Deleted' }]);
  assert.deepEqual(entries().map(entry => [entry.getAttribute('role'), entry.hasAttribute('aria-checked')]), [['menuitem', false], ['menuitem', false]]);
  assert.equal(doc.activeElement, entries()[0]);
});

test('Up and Down move through the entries and wrap; Home and End jump; the menu takes those keys', () => {
  const { doc, entries } = setup();
  const [system, light, dark] = entries();
  const down = keydown(light, 'ArrowDown');
  assert.equal(doc.activeElement, dark);
  assert.equal(down.defaultPrevented, true);
  keydown(dark, 'ArrowDown');
  assert.equal(doc.activeElement, system);
  keydown(system, 'ArrowUp');
  assert.equal(doc.activeElement, dark);
  keydown(dark, 'Home');
  assert.equal(doc.activeElement, system);
  keydown(system, 'End');
  assert.equal(doc.activeElement, dark);
});

test('a menu with no entries ignores Up, Down, Home and End, and Tab still closes it', () => {
  const { menu } = setup([]);
  const keys = ['ArrowDown', 'ArrowUp', 'Home', 'End'].map(key => [key, keydown(menu.element, key).defaultPrevented]);
  assert.deepEqual(keys, [['ArrowDown', false], ['ArrowUp', false], ['Home', false], ['End', false]]);
  assert.equal(menu.isOpen(), true);
  keydown(menu.element, 'Tab');
  assert.equal(menu.isOpen(), false);
});

test('choosing an entry acts once, closes the menu and returns focus to its button', () => {
  const { doc, anchor, host, chosen, entries, layers } = setup();
  entries()[2].click();
  assert.deepEqual(chosen, ['dark']);
  assert.equal(host.querySelector('[role="menu"]'), null);
  assert.equal(anchor.getAttribute('aria-expanded'), 'false');
  assert.equal(doc.activeElement, anchor);
  assert.equal(layers.size(), 0);
});

test('Esc (the top layer) closes the menu without choosing, focus back on the button', () => {
  const { doc, anchor, host, chosen, layers } = setup();
  assert.equal(layers.closeTop(), true);
  assert.deepEqual(chosen, []);
  assert.equal(host.querySelector('[role="menu"]'), null);
  assert.equal(doc.activeElement, anchor);
});

test('a click elsewhere closes the menu without choosing; a click on its own button is left to the button', () => {
  const { host, anchor, elsewhere, chosen, layers } = setup();
  anchor.click();
  assert.ok(host.querySelector('[role="menu"]'), 'the button decides what its own click does');
  elsewhere.click();
  assert.equal(host.querySelector('[role="menu"]'), null);
  assert.deepEqual(chosen, []);
  assert.equal(layers.size(), 0);
});

test('Tab leaves the menu and closes it; close is safe to call twice', () => {
  const { host, entries, menu } = setup();
  keydown(entries()[0], 'Tab');
  assert.equal(host.querySelector('[role="menu"]'), null);
  menu.close();
  assert.equal(menu.isOpen(), false);
});
