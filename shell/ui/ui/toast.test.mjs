import test from 'node:test';
import assert from 'node:assert/strict';
import { createDocument } from '../testing/fake-dom.js';
import { createToaster } from './toast.js';
import { strictTranslator } from '../testing/strict-i18n.js';
import { DICTIONARIES } from '../main.js';

function setup() {
  const doc = createDocument();
  const host = doc.createElement('div');
  doc.body.append(host);
  const timers = new Map();
  let next = 1;
  const toaster = createToaster({
    doc, host, t: strictTranslator(DICTIONARIES, 'shell'),
    schedule: (fn, ms) => { timers.set(next, { fn, ms }); return next++; },
    cancel: id => timers.delete(id),
  });
  const fire = () => { for (const [id, { fn }] of [...timers]) { timers.delete(id); fn(); } };
  return { doc, host, toaster, timers, fire };
}

test('an info toast is a status message; an error toast is an alert with the core\'s words (W33)', () => {
  const { host, toaster } = setup();
  toaster.show('Copied');
  toaster.show('ValueError: stop capture before claiming a device', { kind: 'error' });
  const [info, error] = host.querySelectorAll('.toast');
  assert.equal(info.getAttribute('role'), 'status');
  assert.equal(error.getAttribute('role'), 'alert');
  assert.ok(error.classList.contains('toast-error'));
  assert.equal(error.querySelector('.toast-text').textContent, 'ValueError: stop capture before claiming a device');
});

test('a toast leaves by itself: 4 seconds for news, 8 for an error, or the time given', () => {
  const { host, toaster, timers, fire } = setup();
  toaster.show('Saved');
  toaster.show('Refused', { kind: 'error' });
  toaster.show('Exported', { timeout: 6000 });
  assert.deepEqual([...timers.values()].map(timer => timer.ms), [4000, 8000, 6000]);
  fire();
  assert.equal(host.querySelectorAll('.toast').length, 0);
});

test('Dismiss removes a toast at once and stops its timer', () => {
  const { host, toaster, timers } = setup();
  toaster.show('Saved');
  const button = host.querySelector('.toast button');
  assert.equal(button.getAttribute('aria-label'), 'Dismiss');
  button.click();
  assert.equal(host.querySelectorAll('.toast').length, 0);
  assert.equal(timers.size, 0);
});

test('at most three toasts show; a fourth pushes out the oldest', () => {
  const { host, toaster, timers } = setup();
  for (const words of ['one', 'two', 'three', 'four']) toaster.show(words);
  assert.deepEqual([...host.querySelectorAll('.toast-text')].map(node => node.textContent), ['two', 'three', 'four']);
  assert.equal(timers.size, 3);
});

test('words are shown as text, never markup', () => {
  const { host, toaster } = setup();
  toaster.show('<b>bold</b>');
  assert.equal(host.querySelector('.toast-text').textContent, '<b>bold</b>');
  assert.equal(host.querySelector('.toast-text').children.length, 0);
});
