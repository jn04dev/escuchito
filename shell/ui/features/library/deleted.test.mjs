// The Deleted view (UI-9, W32): the library feature's page at #/deleted, mounted by the shell in
// the fake window over the fake core, whose library holds two recordings in Deleted (106 and
// 199) and keeps them 30 days (deleted_retention_days).
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { createFakeCore } from '../../testing/fake-core.js';
import { FakeEvent } from '../../testing/fake-dom.js';
import * as library from './library.js';

const start = (options = {}) => startInFakeWindow({ hash: '#/deleted', ...options, overrides: { library } });
const page = doc => doc.querySelector('[data-slot="page"]');
const listed = doc => [...page(doc).querySelectorAll('.recording')].map(node => Number(node.dataset.id));
const row = (doc, id) => page(doc).querySelector(`.recording[data-id="${id}"]`);
const deleted = (core, id) => core.data.recordings.find(r => r.id === id)?.deleted ?? null;

test('Deleted lists what is in Deleted by day, says how long it stays, and Restore brings one back (UI-9)', async () => {
  const { doc, core, settle } = await start();
  assert.equal(page(doc).querySelector('.deleted-title').textContent, 'Deleted');
  assert.equal(page(doc).querySelector('.deleted-help').textContent, 'Recordings stay in Deleted for 30 days, then their files move to the Mac Trash.');
  assert.deepEqual([...page(doc).querySelectorAll('.day')].map(day => day.dataset.day), ['2026-11-17', '2026-11-16']);
  assert.deepEqual(listed(doc), [199, 106]);
  const restore = row(doc, 106).querySelector('button[data-action="restore"]');
  assert.equal(restore.textContent, 'Restore');
  restore.click();
  await settle();
  assert.equal(deleted(core, 106), false);
  assert.deepEqual(listed(doc), [199]);
  assert.equal(doc.querySelector('.toast .toast-text').textContent, '1 recording restored.');
});

test('several in Deleted are restored at once from the selection (UI-9)', async () => {
  const { doc, core, settle } = await start();
  for (const id of [199, 106]) {
    const box = row(doc, id).querySelector('input.recording-select');
    box.checked = true;
    box.dispatchEvent(new FakeEvent('click', { bubbles: true }));
  }
  const bar = page(doc).querySelector('.selection-bar');
  assert.equal(bar.querySelector('.selection-count').textContent, '2 selected');
  assert.deepEqual([...bar.querySelectorAll('button')].map(button => button.dataset.action), ['restore', 'clear']);
  bar.querySelector('button[data-action="restore"]').click();
  await settle();
  assert.deepEqual([deleted(core, 199), deleted(core, 106)], [false, false]);
  assert.equal(page(doc).querySelector('.deleted-empty').textContent, 'Nothing is in Deleted.');
  assert.equal(page(doc).querySelector('.selection-bar').hidden, true);
});

test('Empty Deleted asks first, and only on the confirm moves the files to the Mac Trash (UI-9)', async () => {
  const { doc, core, settle } = await start();
  const empty = page(doc).querySelector('button[data-action="empty-deleted"]');
  assert.equal(empty.textContent, 'Empty Deleted…');
  empty.click();
  const sheet = doc.querySelector('.sheet');
  assert.equal(sheet.querySelector('.sheet-title').textContent, 'Empty Deleted');
  assert.deepEqual([...sheet.querySelectorAll('.sheet-body p')].map(p => p.textContent), [
    'Move the files of the 2 recordings in Deleted to the Mac Trash now?',
    'They leave Escuchito. To get a file back afterwards, use the Trash in Finder.']);
  assert.deepEqual([...sheet.querySelectorAll('.sheet-actions button')].map(button => [button.dataset.action, button.textContent]), [['cancel', 'Cancel'], ['empty', 'Move to Mac Trash']]);
  sheet.querySelector('button[data-action="cancel"]').click();
  await settle();
  assert.deepEqual([deleted(core, 199), deleted(core, 106)], [true, true], 'Cancel moves nothing');
  page(doc).querySelector('button[data-action="empty-deleted"]').click();
  doc.querySelector('.sheet button[data-action="empty"]').click();
  await settle();
  assert.deepEqual([deleted(core, 199), deleted(core, 106)], [null, null]);
  assert.equal(page(doc).querySelector('.deleted-empty').textContent, 'Nothing is in Deleted.');
  assert.equal(page(doc).querySelector('button[data-action="empty-deleted"]').disabled, true);
  assert.equal(doc.querySelector('.toast .toast-text').textContent, '2 recordings moved to the Mac Trash.');
});

test('W32: a clean-up that needs attention shows its paragraph in Deleted with the core\'s reason (the fake core with trash.last_error set)', async () => {
  const quiet = await start();
  assert.equal(quiet.doc.querySelectorAll('[data-slot="page"] .trash-error').length, 0);
  const { doc, core } = await start({ core: { state: ['trash-error'] } });
  assert.equal((await core.call('status')).trash.last_error, 'File changed since Trash was requested; left untouched');
  const paragraph = page(doc).querySelector('.trash-error');
  assert.equal(paragraph.textContent, 'The last clean-up needs attention: File changed since Trash was requested; left untouched');
  assert.equal(paragraph.getAttribute('role'), 'alert');
});

test('Deleted reads its days through the library\'s model, once per refresh, and only while it is open', async () => {
  const asked = [];
  const wrap = core => ({ ...core, call: async (method, params) => { if (method === 'library.days' && params?.deleted) asked.push(params); return core.call(method, params); } });
  const { core, env, settle } = await start({ hash: '#/', wrap });
  await core.call('transcripts.batch', { ids: [102], action: 'delete' });
  await settle();
  assert.equal(asked.length, 0, 'not read before Deleted opens');
  env.location.hash = '#/deleted';
  await settle();
  assert.equal(asked.length, 1);
  await core.call('transcripts.batch', { ids: [103], action: 'delete' });
  await settle();
  assert.equal(asked.length, 2, 'read again on library_changed');
  env.location.hash = '#/';
  await settle();
  await core.call('transcripts.batch', { ids: [101], action: 'delete' });
  await settle();
  assert.equal(asked.length, 2, 'not read once Deleted is closed');
});

test('the Deleted page asks the core nothing itself: the model alone calls the library\'s methods', () => {
  const source = readFileSync(new URL('./deleted.js', import.meta.url), 'utf8');
  assert.deepEqual(source.split('\n').filter(line => /\bcall\(/.test(line)).map(line => line.trim()), []);
});

test('a refresh on its way when "Show earlier days" is pressed in Deleted is not thrown away: a recording restored elsewhere leaves Deleted', async () => {
  const core = createFakeCore({ schedule: fn => setImmediate(fn) });
  await core.call('transcripts.batch', { ids: core.data.recordings.map(r => r.id), action: 'delete' });
  let hold = false;
  const held = [];
  const wrap = inner => ({ ...inner, call: async (method, params) => { if (hold && method === 'library.days') await new Promise(go => held.push(go)); return inner.call(method, params); } });
  const { doc, settle } = await start({ fakeCore: core, wrap });
  const [first] = listed(doc);
  hold = true;
  await core.call('transcripts.batch', { ids: [first], action: 'restore' });
  await settle();
  page(doc).querySelector('button[data-action="more-days"]').click();
  await settle();
  hold = false;
  for (const go of held.splice(0)) { go(); await settle(); }
  assert.equal(listed(doc).includes(first), false);
});

test('Empty Deleted reports partial failures and preserved external files as separate toasts', async () => {
  const wrap = core => ({
    ...core,
    call: async (method, params) => (method === 'transcripts.empty_deleted'
      ? { trashed: 1, failed: 1, errors: [{ error: 'permission denied' }], preserved_external: 2 }
      : core.call(method, params)),
  });
  const { doc, settle } = await start({ wrap });
  page(doc).querySelector('button[data-action="empty-deleted"]').click();
  doc.querySelector('.sheet button[data-action="empty"]').click();
  await settle();
  const toasts = [...doc.querySelectorAll('.toast .toast-text')].map(node => node.textContent);
  assert.ok(toasts.includes('1 recording moved to the Mac Trash.'), toasts.join(' | '));
  assert.ok(toasts.includes('1 could not be moved to the Mac Trash: permission denied'), toasts.join(' | '));
  assert.ok(toasts.includes('2 files outside Escuchito were kept.'), toasts.join(' | '));
});
