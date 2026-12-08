import test from 'node:test';
import assert from 'node:assert/strict';
import { createKeys } from './keys.js';

// Elements as a tree: `contains` walks up from the other node, as the DOM's does.
function el(parent = null, tagName = 'DIV', extra = {}) {
  const node = { parent, tagName, ...extra };
  node.contains = other => { for (let at = other; at; at = at.parent) if (at === node) return true; return false; };
  return node;
}

function press(key, target, modifiers = {}) {
  return {
    key, target, metaKey: false, ctrlKey: false, altKey: false, shiftKey: false, isComposing: false, ...modifiers,
    defaultPrevented: false, preventDefault() { this.defaultPrevented = true; },
  };
}

function setup({ layerOpen = false } = {}) {
  const body = el(null, 'BODY');
  const main = el(body);
  const recent = el(main);
  const row = el(recent, 'BUTTON');
  const reader = el(main);
  const speakers = el(reader);
  const chip = el(speakers, 'BUTTON');
  const search = el(body, 'INPUT', { type: 'search' });
  const notes = el(reader, 'TEXTAREA');
  const heard = [];
  let searchFocused = 0;
  let layers = layerOpen ? 1 : 0;
  const keys = createKeys({ document: { addEventListener() {}, removeEventListener() {} } }, {
    focusSearch: () => { searchFocused += 1; },
    closeTopLayer: () => (layers > 0 ? (layers -= 1, true) : false),
    layerOpen: () => layers > 0,
  });
  const listen = name => (key, event, info) => { heard.push([name, key, info.inText]); return true; };
  keys.register('library', recent, listen('library'));
  keys.register('reader', reader, listen('reader'));
  keys.register('speakers', speakers, listen('speakers'));
  keys.register('search', search, listen('search'));
  return { keys, body, row, chip, reader, search, notes, heard, focused: () => searchFocused, layers: () => layers };
}

test('Cmd+F, Cmd+K and / focus search, and the key goes no further', () => {
  const s = setup();
  for (const event of [press('f', s.row, { metaKey: true }), press('K', s.chip, { metaKey: true }), press('/', s.body)]) {
    assert.equal(s.keys.handle(event), true);
    assert.equal(event.defaultPrevented, true);
  }
  assert.equal(s.focused(), 3);
  assert.deepEqual(s.heard, []);
});

test('/ typed into a text field is typing, but Cmd+F there still moves to search', () => {
  const s = setup();
  const slash = press('/', s.search);
  assert.equal(s.keys.handle(slash), false);
  assert.equal(slash.defaultPrevented, false);
  assert.equal(s.keys.handle(press('f', s.notes, { metaKey: true })), true);
  assert.equal(s.focused(), 1);
});

test('Up, Down, Enter, Space and Esc reach the feature that holds focus, by name', () => {
  const s = setup();
  for (const key of ['ArrowUp', 'ArrowDown', 'Enter', ' ', 'Escape']) {
    const event = press(key, s.row);
    assert.equal(s.keys.handle(event), true);
    assert.equal(event.defaultPrevented, true);
  }
  assert.deepEqual(s.heard, [['library', 'up', false], ['library', 'down', false], ['library', 'enter', false], ['library', 'space', false], ['library', 'escape', false]]);
});

test('the innermost feature holding focus hears the key', () => {
  const s = setup();
  s.keys.handle(press(' ', s.chip));
  s.keys.handle(press('Enter', s.reader));
  assert.deepEqual(s.heard, [['speakers', 'space', false], ['reader', 'enter', false]]);
});

test('with focus in no feature, the fallback feature hears the key', () => {
  const s = setup();
  assert.equal(s.keys.handle(press('ArrowDown', s.body)), false, 'no fallback set yet');
  s.keys.setFallback('reader');
  s.keys.handle(press(' ', s.body));
  s.keys.setFallback('library');
  s.keys.handle(press('ArrowDown', s.body));
  assert.deepEqual(s.heard, [['reader', 'space', false], ['library', 'down', false]]);
});

test('Esc closes the top layer first; only then does it reach the feature', () => {
  const s = setup({ layerOpen: true });
  assert.equal(s.keys.handle(press('Escape', s.row)), true);
  assert.equal(s.layers(), 0);
  assert.deepEqual(s.heard, []);
  s.keys.handle(press('Escape', s.row));
  assert.deepEqual(s.heard, [['library', 'escape', false]]);
});

test('in a text field Space types; Enter, Esc, Up and Down reach the field\'s feature', () => {
  const s = setup();
  const space = press(' ', s.search);
  assert.equal(s.keys.handle(space), false);
  assert.equal(space.defaultPrevented, false);
  for (const key of ['Enter', 'Escape', 'ArrowDown', 'ArrowUp']) s.keys.handle(press(key, s.search));
  assert.deepEqual(s.heard.map(([name, key, inText]) => `${name}:${key}:${inText}`), ['search:enter:true', 'search:escape:true', 'search:down:true', 'search:up:true']);
});

test('in a text area only Esc is routed; the arrows, Enter and Space stay with the text', () => {
  const s = setup();
  for (const key of ['ArrowUp', 'Enter', ' ']) assert.equal(s.keys.handle(press(key, s.notes)), false);
  s.keys.handle(press('Escape', s.notes));
  assert.deepEqual(s.heard, [['reader', 'escape', true]]);
});

test('keys with Cmd, Ctrl or Alt, keys a control already took, and keys mid-composition are left alone', () => {
  const s = setup();
  const taken = press('ArrowDown', s.row);
  taken.defaultPrevented = true;
  for (const event of [press('ArrowUp', s.row, { metaKey: true }), press('Enter', s.row, { ctrlKey: true }), press(' ', s.row, { altKey: true }), taken, press('Enter', s.row, { isComposing: true })]) {
    s.keys.handle(event);
  }
  assert.deepEqual(s.heard, []);
});

test('a feature that does not want the key leaves it to the page', () => {
  const s = setup();
  const off = s.keys.register('quiet', s.row, () => false);
  const event = press('Enter', s.row);
  assert.equal(s.keys.handle(event), false);
  assert.equal(event.defaultPrevented, false);
  off();
  s.keys.handle(press('Enter', s.row));
  assert.deepEqual(s.heard, [['library', 'enter', false]]);
});

test('start listens for keydown on the document and stop ends it', () => {
  const added = [];
  const removed = [];
  const keys = createKeys({ document: { addEventListener: (type, fn) => added.push(type), removeEventListener: (type, fn) => removed.push(type) } }, { focusSearch() {}, closeTopLayer: () => false });
  keys.start();
  keys.stop();
  assert.deepEqual([added, removed], [['keydown'], ['keydown']]);
});

test('while a sheet or menu is open, the search keys leave focus where the layer holds it', () => {
  const s = setup({ layerOpen: true });
  for (const event of [press('f', s.row, { metaKey: true }), press('/', s.body)]) {
    assert.equal(s.keys.handle(event), false);
    assert.equal(event.defaultPrevented, false);
  }
  assert.equal(s.focused(), 0);
});

test('while a sheet or menu is open, Up, Down, Enter and Space reach no feature and are left to the layer', () => {
  const s = setup({ layerOpen: true });
  s.keys.setFallback('library');
  for (const target of [s.row, s.body]) {
    for (const key of ['ArrowUp', 'ArrowDown', 'Enter', ' ']) {
      const event = press(key, target);
      assert.equal(s.keys.handle(event), false, key);
      assert.equal(event.defaultPrevented, false, key);
    }
  }
  assert.deepEqual(s.heard, []);
});
