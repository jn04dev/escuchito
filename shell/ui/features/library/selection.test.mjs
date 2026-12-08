// Several recordings at once (UI-9): the library feature mounted by the shell in the fake
// window over the fake core (today is Friday 20 November 2026).
import test from 'node:test';
import assert from 'node:assert/strict';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { FakeEvent } from '../../testing/fake-dom.js';
import * as library from './library.js';

const start = (options = {}) => startInFakeWindow({ ...options, overrides: { library } });
const recent = doc => doc.querySelector('[data-slot="recent"]');
const row = (doc, id) => recent(doc).querySelector(`.recording[data-id="${id}"]`);
const listed = doc => [...recent(doc).querySelectorAll('.recording')].map(node => Number(node.dataset.id));
const checked = doc => [...recent(doc).querySelectorAll('.recording')].filter(node => node.querySelector('input.recording-select').checked).map(node => Number(node.dataset.id));
const bar = doc => recent(doc).querySelector('.selection-bar');

// A press on a row's checkbox, as a browser gives it: the box changes, then the click arrives.
function press(doc, id, { shift = false } = {}) {
  const box = row(doc, id).querySelector('input.recording-select');
  box.checked = !box.checked;
  box.dispatchEvent(new FakeEvent('click', { bubbles: true, shiftKey: shift }));
}

test('checking recordings selects them, Shift selects the range between, and the bar counts them; the export sheet reads them (UI-9)', async () => {
  const { doc } = await start();
  assert.equal(bar(doc).hidden, true, 'no bar with nothing selected');
  const box = row(doc, 101).querySelector('input.recording-select');
  assert.equal(box.getAttribute('aria-label'), 'Select Planning the lentil recipe');
  press(doc, 101);
  assert.equal(bar(doc).hidden, false);
  assert.equal(bar(doc).querySelector('.selection-count').textContent, '1 selected');
  press(doc, 104, { shift: true });
  assert.deepEqual(checked(doc), [101, 102, 103, 104]);
  assert.equal(bar(doc).querySelector('.selection-count').textContent, '4 selected');
  assert.deepEqual(library.currentSelection(), [101, 102, 103, 104]);
  press(doc, 102);
  assert.deepEqual(library.currentSelection(), [101, 103, 104]);
  assert.deepEqual([...bar(doc).querySelectorAll('button')].map(button => button.dataset.action), ['export', 'delete', 'clear']);
  bar(doc).querySelector('button[data-action="clear"]').click();
  assert.deepEqual(checked(doc), []);
  assert.deepEqual(library.currentSelection(), []);
});

test('Delete moves the selection to Deleted, and the toast\'s Undo brings it back (UI-9)', async () => {
  const { doc, core, settle } = await start();
  press(doc, 101);
  press(doc, 102);
  bar(doc).querySelector('button[data-action="delete"]').click();
  await settle();
  const deleted = id => core.data.recordings.find(r => r.id === id).deleted;
  assert.deepEqual([deleted(101), deleted(102), deleted(103)], [true, true, false]);
  assert.deepEqual(listed(doc).slice(0, 2), [103, 104]);
  assert.deepEqual(library.currentSelection(), [], 'a deleted selection is gone');
  const toast = doc.querySelector('.toast');
  assert.equal(toast.querySelector('.toast-text').textContent, '2 recordings moved to Deleted.');
  toast.querySelector('button[data-action="undo"]').click();
  await settle();
  assert.deepEqual([deleted(101), deleted(102)], [false, false]);
  assert.deepEqual(listed(doc).slice(0, 3), [101, 102, 103]);
  assert.equal([...doc.querySelectorAll('.toast .toast-text')].at(-1).textContent, '2 recordings restored.');
});

test('a row opens its recording in the reader', async () => {
  const { doc, env } = await start();
  const open = row(doc, 103).querySelector('button.recording-open');
  open.click();
  assert.equal(env.location.hash, '#/rec/103');
});

test('a selected recording that leaves the library elsewhere leaves the selection', async () => {
  const { doc, core, settle } = await start();
  press(doc, 101);
  press(doc, 102);
  await core.call('transcripts.batch', { ids: [102], action: 'delete' });
  await settle();
  assert.deepEqual(library.currentSelection(), [101]);
  assert.equal(bar(doc).querySelector('.selection-count').textContent, '1 selected');
});

test('a partial batch failure reports the error toast and keeps only the failed recording selected', async () => {
  const wrap = core => ({
    ...core,
    call: async (method, params) => {
      if (method === 'transcripts.batch' && params.action === 'delete') {
        await core.call(method, { ids: [101], action: 'delete' });
        return { results: [{ id: 101, ok: true }, { id: 102, ok: false, error: 'recording is locked' }] };
      }
      return core.call(method, params);
    },
  });
  const { doc, settle } = await start({ wrap });
  press(doc, 101);
  press(doc, 102);
  bar(doc).querySelector('button[data-action="delete"]').click();
  await settle();
  const toasts = [...doc.querySelectorAll('.toast .toast-text')].map(node => node.textContent);
  assert.ok(toasts.includes('1 recording could not be changed: recording is locked'), toasts.join(' | '));
  assert.ok(toasts.includes('1 recording moved to Deleted.'), toasts.join(' | '));
  assert.deepEqual(library.currentSelection(), [102]);
});

test('right-clicking a transcript row opens a context menu with Delete, updates list/calendar immediately, and Undo restores it', async () => {
  const { doc, core, env, settle } = await start();
  const targetRow = row(doc, 101);
  targetRow.querySelector('.recording-open').focus();
  const ev = new FakeEvent('contextmenu', { bubbles: true, clientX: 260, clientY: 180 });
  targetRow.dispatchEvent(ev);
  assert.equal(ev.defaultPrevented, true);
  const menu = doc.querySelector('.context-menu[role="menu"]');
  assert.ok(menu, 'context menu opened');
  const deleteItem = menu.querySelector('.menu-item[data-id="delete"]');
  assert.ok(deleteItem && deleteItem.classList.contains('menu-item-danger'));

  deleteItem.click();
  await settle();
  assert.equal(doc.querySelector('.context-menu'), null, 'menu closed after click');
  assert.equal(core.data.recordings.find(r => r.id === 101).deleted, true);
  assert.equal(listed(doc).includes(101), false, 'row removed from Recent');
  assert.equal(doc.activeElement?.dataset?.focus, 'open:102', 'focus falls back to next row');

  const toast = doc.querySelector('.toast');
  assert.equal(toast.querySelector('.toast-text').textContent, '1 recording moved to Deleted.');
  toast.querySelector('button[data-action="undo"]').click();
  await settle();
  assert.equal(core.data.recordings.find(r => r.id === 101).deleted, false);
  assert.equal(listed(doc)[0], 101);
  assert.equal(env.location.hash, '');
});

test('right-clicking an in-progress recording disables Delete in the context menu', async () => {
  const part = { id: 9901, session_id: 101, status: 'transcribing', source: 'mic', duration_s: 12 };
  const add = status => ({ ...status, queue: [...(status.queue ?? []), part] });
  const wrap = core => ({
    ...core,
    on: (name, fn) => core.on(name, name === 'status' ? status => fn(add(status)) : fn),
    call: async (method, params) => { const answer = await core.call(method, params); return method === 'status' ? add(answer) : answer; },
  });
  const { doc } = await start({ wrap });
  row(doc, 101).dispatchEvent(new FakeEvent('contextmenu', { bubbles: true, clientX: 220, clientY: 160 }));
  const deleteItem = doc.querySelector('.context-menu .menu-item[data-id="delete"]');
  assert.equal(deleteItem.disabled, true);
  assert.match(deleteItem.getAttribute('title'), /still in progress/i);
});

test('right-clicking a row in Deleted opens a context menu with Restore', async () => {
  const { doc, core, env, settle } = await start({ hash: '#/deleted' });
  const targetRow = doc.querySelector('.deleted .recording[data-id="106"]');
  assert.ok(targetRow, 'deleted recording 106 is shown');
  targetRow.dispatchEvent(new FakeEvent('contextmenu', { bubbles: true, clientX: 240, clientY: 180 }));
  const restoreItem = doc.querySelector('.context-menu .menu-item[data-id="restore"]');
  assert.ok(restoreItem, 'restore item present');
  restoreItem.click();
  await settle();
  assert.equal(core.data.recordings.find(r => r.id === 106).deleted, false);
  assert.equal(env.location.hash, '#/deleted');
});
