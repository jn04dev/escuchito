// The library's keys (UI-15) through the shell's key routing (core/keys.js), and focus kept
// where it was when the list is drawn again: the library feature mounted by the shell in the
// fake window over the fake core.
import test from 'node:test';
import assert from 'node:assert/strict';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { FakeEvent, keydown } from '../../testing/fake-dom.js';
import * as library from './library.js';

const start = (options = {}) => startInFakeWindow({ ...options, overrides: { library } });
const recent = doc => doc.querySelector('[data-slot="recent"]');
const focused = doc => {
  const at = doc.activeElement;
  const row = at?.closest?.('.recording');
  return at?.dataset?.focus ?? (row ? `${at.dataset.action}:${row.dataset.id}` : at?.localName);
};

test('Down and Up move through the rows, Enter opens the one with focus (UI-15)', async () => {
  const { doc, env } = await start();
  keydown(doc.body, 'ArrowDown');
  assert.equal(focused(doc), 'open:101');
  keydown(doc.activeElement, 'ArrowDown');
  keydown(doc.activeElement, 'ArrowDown');
  assert.equal(focused(doc), 'open:103');
  keydown(doc.activeElement, 'ArrowUp');
  assert.equal(focused(doc), 'open:102');
  const enter = keydown(doc.activeElement, 'Enter');
  assert.equal(enter.defaultPrevented, true);
  assert.equal(env.location.hash, '#/rec/102');
});

test('Space checks the row with focus; Esc clears the selection first, then the search', async () => {
  const { doc, env, settle } = await start({ hash: '#/search/lentil' });
  keydown(doc.body, 'ArrowDown');
  assert.equal(focused(doc), 'open:101');
  keydown(doc.activeElement, ' ');
  assert.deepEqual(library.currentSelection(), [101]);
  keydown(doc.activeElement, 'Escape');
  assert.deepEqual(library.currentSelection(), []);
  assert.equal(env.location.hash, '#/search/lentil');
  keydown(doc.activeElement, 'Escape');
  await settle();
  assert.equal(env.location.hash, '#/');
});

test('Down from the search bar goes into the results: rows and passages alike', async () => {
  const { doc, settle } = await start();
  const input = doc.querySelector('[data-search-input]');
  input.focus();
  input.value = 'bakery';
  input.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  keydown(input, 'Enter');
  await settle();
  keydown(input, 'ArrowDown');
  assert.equal(focused(doc), 'open:132');
  keydown(doc.activeElement, 'ArrowDown');
  assert.equal(focused(doc), 'passage:1321:0');
});

test('a list drawn again keeps the focus on the same row', async () => {
  const { doc, core, settle } = await start();
  keydown(doc.body, 'ArrowDown');
  keydown(doc.activeElement, 'ArrowDown');
  assert.equal(focused(doc), 'open:102');
  await core.call('transcripts.batch', { ids: [103], action: 'delete' });
  await settle();
  assert.equal(recent(doc).querySelectorAll('.recording[data-id="103"]').length, 0, 'drawn again');
  assert.equal(focused(doc), 'open:102');
});

test('in Deleted, Down moves through the rows and Space checks one', async () => {
  const { doc } = await start({ hash: '#/deleted' });
  const page = doc.querySelector('[data-slot="page"]');
  page.querySelector('.recording-open').focus();
  assert.equal(focused(doc), 'open:199');
  keydown(doc.activeElement, 'ArrowDown');
  assert.equal(focused(doc), 'open:106');
  keydown(doc.activeElement, ' ');
  assert.equal(page.querySelector('.selection-bar .selection-count').textContent, '1 selected');
});
