// Files (UI-13, MIG-3): the export folder under its new label, the watched folders, and the days
// before Deleted recordings go to the Mac Trash; and the Pendant section's place for L21's
// controls. The folder pickers are the shell's own commands (`choose_folder`, `reveal_path`).
import test from 'node:test';
import assert from 'node:assert/strict';
import * as settings from './settings.js';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { FakeEvent } from '../../testing/fake-dom.js';

const words = node => node?.textContent.replace(/\s+/g, ' ').trim() ?? null;
const status = (host, key) => host.querySelector(`[data-setting="${key}"] .setting-status`);
function set(control, value) {
  control.focus();
  control.value = value;
  control.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  control.dispatchEvent(new FakeEvent('change', { bubbles: true }));
}

// The Files section mounted with the shell's context, its pickers answering `picked` in turn.
async function openFiles({ picked = [], core = {}, wrap } = {}) {
  const window = await startInFakeWindow({ hash: '#/', core, wrap });
  const natives = [];
  const app = { ...window.app, rpc: { ...window.app.rpc, native: async (command, args) => { natives.push([command, args ?? null]); return command === 'choose_folder' ? (picked.shift() ?? null) : null; } } };
  const host = window.doc.createElement('div');
  window.doc.body.append(host);
  const page = settings.mountSettings(host, app, 'files');
  await window.settle();
  return { ...window, app, host, page, natives };
}

test('the export folder is labelled Export folder, shows where exports go, and says only exports go there (MIG-3)', async () => {
  const { host } = await openFiles();
  const row = host.querySelector('[data-setting="transcripts_dir"]');
  assert.equal(words(row.querySelector('.setting-label')), 'Export folder');
  assert.equal(words(row.querySelector('.folder-path')), '/fake-core/export');
  assert.match(words(row.querySelector('.setting-help')), /Exports go only to this folder/);
  assert.match(words(row.querySelector('.setting-help')), /audio and voices stay in Escuchito's own folder/);
});

test('Choose sets a new export folder at once; a picker closed with nothing chosen changes nothing', async () => {
  const { host, core, settle, natives } = await openFiles({ picked: [null, '/fake-core/elsewhere'] });
  host.querySelector('[data-action="choose-export-folder"]').click();
  await settle();
  assert.equal(core.settings().transcripts_dir, '/fake-core/export');
  host.querySelector('[data-action="choose-export-folder"]').click();
  await settle();
  assert.equal(core.settings().transcripts_dir, '/fake-core/elsewhere');
  assert.equal(words(host.querySelector('[data-setting="transcripts_dir"] .folder-path')), '/fake-core/elsewhere');
  assert.equal(words(status(host, 'transcripts_dir')), 'Saved');
  assert.deepEqual(natives.map(([command]) => command), ['choose_folder', 'choose_folder']);
});

test('Show in Finder reveals the export folder', async () => {
  const { host, settle, natives } = await openFiles();
  host.querySelector('[data-action="reveal-export-folder"]').click();
  await settle();
  assert.deepEqual(natives, [['reveal_path', { path: '/fake-core/export' }]]);
});

test('a folder change while recording is refused by the core, and the line says why', async () => {
  const { host, core, settle } = await openFiles({ picked: ['/fake-core/elsewhere'], core: { state: ['recording'] } });
  host.querySelector('[data-action="choose-export-folder"]').click();
  await settle();
  assert.equal(core.settings().transcripts_dir, '/fake-core/export');
  assert.equal(words(status(host, 'transcripts_dir')), 'Not saved: settings change is unavailable while capture or transcription is active');
  assert.equal(words(host.querySelector('[data-setting="transcripts_dir"] .folder-path')), '/fake-core/export');
});

test('watched folders: Add puts a chosen folder in the list once, Remove takes it out, each saved at once', async () => {
  const { host, core, settle } = await openFiles({ picked: ['/fake-core/inbox', '/fake-core/inbox', '/fake-core/drop'] });
  assert.match(words(host.querySelector('[data-setting="watch_folders"]')), /No folders are watched/);
  const add = () => host.querySelector('[data-action="add-watch-folder"]').click();
  add();
  await settle();
  add();
  await settle();
  add();
  await settle();
  assert.deepEqual(core.settings().watch_folders, ['/fake-core/inbox', '/fake-core/drop']);
  assert.deepEqual([...host.querySelectorAll('.watch-folder .folder-path')].map(words), ['/fake-core/inbox', '/fake-core/drop']);
  host.querySelector('.watch-folder [data-action="remove-watch-folder"]').click();
  await settle();
  assert.deepEqual(core.settings().watch_folders, ['/fake-core/drop']);
  assert.match(words(host.querySelector('[data-setting="watch_folders"] .setting-help')), /imports new audio files/);
});

// A fake core whose settings.set waits for `release()`.
function heldSettings() {
  const held = [];
  return {
    wrap: inner => ({ ...inner, call: (method, params) => (method === 'settings.set' ? new Promise(done => held.push(() => done(inner.call(method, params)))) : inner.call(method, params)) }),
    release: () => { while (held.length) held.shift()(); },
  };
}
const shownFolders = host => [...host.querySelectorAll('.watch-folder .folder-path')].map(words);
const removeFolder = (host, folder) => [...host.querySelectorAll('.watch-folder')].find(item => words(item.querySelector('.folder-path')) === folder)
  .querySelector('[data-action="remove-watch-folder"]').click();
const ABC = ['/fake-core/a', '/fake-core/b', '/fake-core/c'];

test('two removals while the first is still saving both hold: the second builds on the first', async () => {
  const { wrap, release } = heldSettings();
  const { host, core, settle } = await openFiles({ wrap, core: { settings: { watch_folders: ABC } } });
  removeFolder(host, '/fake-core/a');
  await settle();
  removeFolder(host, '/fake-core/b');
  await settle();
  release();
  await settle();
  release();
  await settle();
  assert.deepEqual(core.settings().watch_folders, ['/fake-core/c']);
  assert.deepEqual(shownFolders(host), ['/fake-core/c']);
  assert.equal(words(status(host, 'watch_folders')), 'Saved');
});

test('two folders added while the first is still saving are both kept', async () => {
  const { wrap, release } = heldSettings();
  const { host, core, settle } = await openFiles({ wrap, picked: ['/fake-core/d', '/fake-core/e'], core: { settings: { watch_folders: ['/fake-core/a'] } } });
  host.querySelector('[data-action="add-watch-folder"]').click();
  await settle();
  host.querySelector('[data-action="add-watch-folder"]').click();
  await settle();
  release();
  await settle();
  release();
  await settle();
  assert.deepEqual(core.settings().watch_folders, ['/fake-core/a', '/fake-core/d', '/fake-core/e']);
  assert.deepEqual(shownFolders(host), ['/fake-core/a', '/fake-core/d', '/fake-core/e']);
});

test('a removal shows at once; refused by the core, the list the core holds comes back', async () => {
  const { wrap, release } = heldSettings();
  const { host, core, settle } = await openFiles({ wrap, core: { settings: { watch_folders: ABC } } });
  removeFolder(host, '/fake-core/a');
  await settle();
  assert.deepEqual(shownFolders(host), ['/fake-core/b', '/fake-core/c']);
  core.force('recording');
  release();
  await settle();
  assert.deepEqual(core.settings().watch_folders, ABC);
  assert.deepEqual(shownFolders(host), ABC);
  assert.match(words(status(host, 'watch_folders')), /^Not saved: settings change is unavailable/);
});

test('days before the Trash: 7, 30, 90 days, Never and a custom number; each saved at once', async () => {
  const { host, core, settle } = await openFiles();
  const select = host.querySelector('#settings-deleted-retention');
  assert.deepEqual([...select.querySelectorAll('option')].map(o => [o.getAttribute('value'), words(o)]),
    [['7', '7 days'], ['30', '30 days'], ['90', '90 days'], ['0', 'Never automatically'], ['custom', 'Custom…']]);
  assert.equal(select.value, '30');
  const custom = host.querySelector('#settings-deleted-days');
  assert.equal(custom.closest('.custom-days').hidden, true);
  set(select, '90');
  await settle();
  assert.equal(core.settings().deleted_retention_days, 90);
  set(select, '0');
  await settle();
  assert.equal(core.settings().deleted_retention_days, 0);
  set(select, 'custom');
  await settle();
  assert.equal(custom.closest('.custom-days').hidden, false);
  assert.equal(core.settings().deleted_retention_days, 0, 'Custom alone saves nothing');
  set(custom, '45');
  await settle();
  assert.equal(core.settings().deleted_retention_days, 45);
  assert.equal(words(status(host, 'deleted_retention_days')), 'Saved');
});

test('a custom number of days outside 1 to 3,650 is refused here and kept in its field', async () => {
  const { host, core, settle } = await openFiles({ core: { settings: { deleted_retention_days: 45 } } });
  const select = host.querySelector('#settings-deleted-retention');
  const custom = host.querySelector('#settings-deleted-days');
  assert.equal(select.value, 'custom');
  assert.equal(custom.value, '45');
  for (const bad of ['0', '3651', '2.5', 'ten']) {
    set(custom, bad);
    await settle();
    assert.equal(core.settings().deleted_retention_days, 45, bad);
    assert.equal(status(host, 'deleted_retention_days').dataset.state, 'invalid', bad);
    assert.equal(custom.value, bad);
  }
});

// A preset on its way, then a custom 0 refused here, then a valid 45 committed behind it; with
// `refuseSecond`, the core refuses the 45.
async function correctedWhileSaving({ refuseSecond = false } = {}) {
  const { wrap: hold, release } = heldSettings();
  let sets = 0;
  const refusing = inner => ({ ...inner, call: (method, params) => (method === 'settings.set' && ++sets === 2
    ? Promise.reject(new Error('ValueError: settings could not be written')) : inner.call(method, params)) });
  const opened = await openFiles({ wrap: refuseSecond ? inner => hold(refusing(inner)) : hold });
  const { host, settle } = opened;
  const select = host.querySelector('#settings-deleted-retention');
  const custom = host.querySelector('#settings-deleted-days');
  set(select, '90');
  await settle();
  set(select, 'custom');
  set(custom, '0');
  await settle();
  assert.equal(status(host, 'deleted_retention_days').dataset.state, 'invalid');
  set(custom, '45');
  await settle();
  release();
  await settle();
  return { ...opened, select, custom, release };
}

test('a value refused here, then corrected while a save is on its way, ends with Saved on the line', async () => {
  const { host, core, settle, custom, release } = await correctedWhileSaving();
  release();
  await settle();
  assert.equal(core.settings().deleted_retention_days, 45);
  assert.equal(custom.value, '45');
  assert.equal(custom.getAttribute('aria-invalid'), null);
  assert.equal(status(host, 'deleted_retention_days').dataset.state, 'saved');
  assert.equal(words(status(host, 'deleted_retention_days')), 'Saved');
});

test('a value refused here, then corrected while a save is on its way and refused by the core, says Not saved', async () => {
  const { host, core, settle, select, release } = await correctedWhileSaving({ refuseSecond: true });
  release();
  await settle();
  assert.equal(core.settings().deleted_retention_days, 90);
  assert.equal(select.value, '90');
  assert.equal(status(host, 'deleted_retention_days').dataset.state, 'failed');
  assert.equal(words(status(host, 'deleted_retention_days')), 'Not saved: settings could not be written');
});

test('Files says what the Trash keeps and links to the Deleted view', async () => {
  const { host, app, settle } = await openFiles();
  assert.match(words(host.querySelector('[data-setting="deleted_retention_days"] .setting-help')), /move to the Mac Trash/);
  host.querySelector('[data-action="open-deleted"]').click();
  await settle();
  assert.equal(app.router.current().name, 'deleted');
});

test('the Pendant section holds the place L21\'s controls mount into', async () => {
  const { doc } = await startInFakeWindow({ hash: '#/settings/pendant', overrides: { settings } });
  const host = doc.querySelector('.settings-section [data-mount="pendant-settings"]');
  assert.ok(host, 'the mount point is there');
});
