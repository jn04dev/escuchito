import test from 'node:test';
import assert from 'node:assert/strict';
import { createDocument, keydown } from '../testing/fake-dom.js';
import { createLayers } from './layers.js';
import { openSheet } from './sheet.js';
import { strictTranslator } from '../testing/strict-i18n.js';
import { DICTIONARIES } from '../main.js';

function setup({ body, onAction } = {}) {
  const doc = createDocument();
  const opener = doc.createElement('button');
  const host = doc.createElement('div');
  doc.body.append(opener, host);
  opener.focus();
  const layers = createLayers();
  const events = [];
  const sheet = openSheet({
    doc, layers, host, t: strictTranslator(DICTIONARIES, 'shell'),
    title: 'Empty Deleted?', body: body ?? 'The recordings go to the Mac Trash.',
    actions: [{ id: 'cancel', label: 'Cancel' }, { id: 'empty', label: 'Empty Deleted', kind: 'danger' }],
    onAction: onAction ?? (id => { events.push(['action', id]); }),
    onClose: reason => events.push(['close', reason]),
  });
  return { doc, opener, host, layers, events, sheet };
}

test('a sheet is a modal dialog named by its title, over a scrim', () => {
  const { host } = setup();
  const dialog = host.querySelector('[role="dialog"]');
  assert.equal(dialog.getAttribute('aria-modal'), 'true');
  const title = host.querySelector(`#${dialog.getAttribute('aria-labelledby')}`);
  assert.equal(title.textContent, 'Empty Deleted?');
  assert.ok(dialog.closest('.sheet-scrim'));
  assert.equal(dialog.querySelector('.sheet-body').textContent, 'The recordings go to the Mac Trash.');
  assert.ok(dialog.querySelector('[data-action="empty"]').classList.contains('button-danger'));
});

test('focus starts on the first field of the body, or on the first action when there is none', () => {
  const plain = setup();
  assert.equal(plain.doc.activeElement.dataset.action, 'cancel');
  const withField = setup({ body: ({ h }) => [h('label', {}, 'Name'), h('input', { type: 'text' })] });
  assert.equal(withField.doc.activeElement.localName, 'input');
});

test('Tab and Shift+Tab stay inside the sheet', () => {
  const { doc, host } = setup();
  const [close, cancel, empty] = host.querySelectorAll('button');
  empty.focus();
  assert.equal(keydown(empty, 'Tab').defaultPrevented, true);
  assert.equal(doc.activeElement, close);
  keydown(close, 'Tab', { shiftKey: true });
  assert.equal(doc.activeElement, empty);
  cancel.focus();
  assert.equal(keydown(cancel, 'Tab', { shiftKey: true }).defaultPrevented, false, 'a move inside is left to the page');
  assert.equal(doc.activeElement, cancel);
});

test('an action acts, closes the sheet and returns focus where it was', () => {
  const { doc, opener, host, layers, events } = setup();
  host.querySelector('[data-action="empty"]').click();
  assert.deepEqual(events, [['action', 'empty'], ['close', 'empty']]);
  assert.equal(host.querySelector('[role="dialog"]'), null);
  assert.equal(doc.activeElement, opener);
  assert.equal(layers.size(), 0);
});

test('an action that answers false keeps the sheet open', () => {
  const { host, sheet } = setup({ onAction: () => false });
  host.querySelector('[data-action="empty"]').click();
  assert.equal(sheet.isOpen(), true);
  assert.ok(host.querySelector('[role="dialog"]'));
});

test('Esc (the top layer) and the close button close it with their reason', () => {
  const escape = setup();
  escape.layers.closeTop();
  assert.deepEqual(escape.events, [['close', 'escape']]);
  assert.equal(escape.doc.activeElement, escape.opener);
  const button = setup();
  const close = button.host.querySelector('.sheet-close');
  assert.equal(close.getAttribute('aria-label'), 'Close');
  close.click();
  assert.deepEqual(button.events, [['close', 'close']]);
  button.sheet.close('again');
  assert.equal(button.events.length, 1);
});

test('an action that opens a second sheet leaves focus inside the second', () => {
  const doc = createDocument();
  const opener = doc.createElement('button');
  const host = doc.createElement('div');
  doc.body.append(opener, host);
  opener.focus();
  const layers = createLayers();
  const t = strictTranslator(DICTIONARIES, 'shell');
  let next = null;
  openSheet({
    doc, layers, host, t, title: 'First', body: 'One',
    actions: [{ id: 'cancel', label: 'Cancel' }, { id: 'next', label: 'Next' }],
    onAction: () => { next = openSheet({ doc, layers, host, t, title: 'Second', body: 'Two', actions: [{ id: 'ok', label: 'OK' }] }); },
  });
  host.querySelector('[data-action="next"]').click();
  assert.equal(next.isOpen(), true);
  assert.equal(layers.size(), 1);
  assert.ok(next.element.contains(doc.activeElement), 'focus is inside the second sheet');
  assert.equal(doc.activeElement.dataset.action, 'ok');
});

test('closing a stacked top sheet returns focus to the sheet below it', () => {
  const { doc, host, layers, sheet } = setup();
  const lowerCancel = doc.activeElement;
  assert.ok(sheet.element.contains(lowerCancel));
  const top = openSheet({ doc, layers, host, t: strictTranslator(DICTIONARIES, 'shell'), title: 'Top', body: 'Two', actions: [{ id: 'ok', label: 'OK' }] });
  assert.ok(top.element.contains(doc.activeElement));
  layers.closeTop();
  assert.equal(top.isOpen(), false);
  assert.equal(doc.activeElement, lowerCancel);
});

test('closing a sheet while focus has fallen to the page body still returns it where it was', () => {
  const { doc, opener, layers } = setup();
  doc.activeElement.blur();
  assert.equal(doc.activeElement, doc.body);
  layers.closeTop();
  assert.equal(doc.activeElement, opener);
});
