import test from 'node:test';
import assert from 'node:assert/strict';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { FakeEvent } from '../../testing/fake-dom.js';
import { openExportSheet } from './export.js';

const change = (element, checked) => { element.checked = checked; element.dispatchEvent(new FakeEvent('change', { bubbles: true })); };
const words = node => [...node.querySelectorAll('.export-result p, .export-result li')].map(one => one.textContent);

async function open(ids, { core = {}, language = 'en' } = {}) {
  const calls = [];
  const wrap = fake => ({ ...fake, call: (method, params) => { calls.push([method, params]); return fake.call(method, params); } });
  const kit = await startInFakeWindow({ core: { ...core, settings: { language } }, wrap });
  const native = [];
  kit.app.rpc.native = async (command, args) => { native.push([command, args]); return null; };
  openExportSheet(kit.app, ids);
  const sheet = kit.doc.querySelector('.sheet');
  return { ...kit, calls, native, sheet, pick: value => change(sheet.querySelector(`input[name="export-format"][value="${value}"]`), true) };
}

test('the sheet offers Markdown, the full record, or plain text, the reading copy; names on or off in both, times for plain text (UI-8)', async () => {
  const { sheet, pick } = await open([101]);
  assert.equal(sheet.querySelector('.sheet-title').textContent, 'Export recording');
  const formats = [...sheet.querySelectorAll('input[name="export-format"]')];
  assert.deepEqual(formats.map(radio => [radio.value, radio.checked]), [['markdown', true], ['text', false]]);
  assert.deepEqual([...sheet.querySelectorAll('.export-format-name')].map(node => node.textContent), ['Markdown, the full record', 'Plain text, the reading copy']);
  const [names, times] = [sheet.querySelector('input[name="export-names"]'), sheet.querySelector('input[name="export-times"]')];
  assert.deepEqual([names.checked, times.disabled], [true, true]);
  pick('text');
  assert.equal(times.disabled, false);
  assert.equal(sheet.querySelector('.export-folder').textContent, 'Files go to /fake-core/export');
});

test('Export runs export.write as a job, then shows where each file went, with Show in Finder', async () => {
  const { sheet, pick, calls, native, settle } = await open([101]);
  pick('text');
  change(sheet.querySelector('input[name="export-times"]'), false);
  sheet.querySelector('[data-action="export"]').click();
  await settle();
  assert.deepEqual(calls.filter(([method]) => method === 'export.write'), [['export.write', { ids: [101], format: 'text', names: true, timestamps: false }]]);
  assert.deepEqual(words(sheet), ['Saved 1 file to /fake-core/export.', 'Planning the lentil recipe - 101.txt']);
  sheet.querySelector('.export-reveal').click();
  await settle();
  assert.deepEqual(native, [['reveal_path', { path: '/fake-core/export/Planning the lentil recipe - 101.txt' }]]);
  assert.equal(sheet.querySelector('[data-action="close"]').textContent, 'Done');
});

test('a selection: each recording the core would not export says why, in the app\'s language, from the code beside it (L13 deferred row 10)', async () => {
  const english = await open([101, 106]);
  english.pick('markdown');
  english.sheet.querySelector('[data-action="export"]').click();
  await english.settle();
  assert.equal(english.sheet.querySelector('.sheet-title').textContent, 'Export 2 recordings');
  const title106 = english.core.data.recordings.find(r => r.id === 106).title;
  assert.deepEqual(words(english.sheet), ['Saved 1 file to /fake-core/export.', 'Planning the lentil recipe - 101.md', '1 recording was not exported:', `${title106}: it is in Deleted. Restore it to export it.`]);
  const spanish = await open([101, 106], { language: 'es' });
  spanish.sheet.querySelector('[data-action="export"]').click();
  await spanish.settle();
  assert.deepEqual(words(spanish.sheet).slice(2), ['1 grabación no se exportó:', `${title106}: está en Eliminadas. Restáurala para exportarla.`]);
});

test('every refusal code has its words, and a file written with its names left out says so (L13 deferred rows 10 and 17)', async () => {
  const codes = ['not_found', 'no_transcript', 'unreadable', 'write_failed', 'error'];
  const handlers = { 'export.write': () => ({ job_id: 501 }) };
  const { sheet, settle, app, core } = await open([101, 102, 103, 104, 105, 107], { core: { handlers } });
  sheet.querySelector('[data-action="export"]').click();
  await settle();
  app.events.emit('job_progress', { job_id: 501, kind: 'export', state: 'done', result: {
    folder: '/fake-core/export', files: [{ id: 101, path: '/fake-core/export/a - 101.md', names_left_out: 'file_differs' }],
    failed: codes.map((code, at) => ({ id: [102, 103, 104, 105, 107][at], code, error: 'English words' })) } });
  await settle();
  const title = id => core.data.recordings.find(r => r.id === id).title;
  assert.deepEqual(words(sheet), [
    'Saved 1 file to /fake-core/export.', 'a - 101.md: written without speaker names, because its published file no longer matches the stored transcript.',
    '5 recordings were not exported:',
    `${title(102)}: it is no longer in the library.`, `${title(103)}: it has no transcript yet.`, `${title(104)}: its published file could not be read.`,
    `${title(105)}: the export folder would not take the file.`, `${title(107)}: it could not be exported.`,
  ]);
});

test('an export that fails as a whole says so; one still running when the sheet closes ends in a toast', async () => {
  const handlers = { 'export.write': () => ({ job_id: 502 }) };
  const failed = await open([101], { core: { handlers } });
  failed.sheet.querySelector('[data-action="export"]').click();
  await failed.settle();
  assert.match(failed.sheet.querySelector('.export-progress').textContent, /^Exporting/);
  failed.app.events.emit('job_progress', { job_id: 502, kind: 'export', state: 'failed', error: 'disk full' });
  await failed.settle();
  assert.deepEqual(words(failed.sheet), ['The export did not finish.']);
  const closed = await open([101], { core: { handlers } });
  closed.sheet.querySelector('[data-action="export"]').click();
  await closed.settle();
  closed.sheet.querySelector('.sheet-close').click();
  closed.app.events.emit('job_progress', { job_id: 502, kind: 'export', state: 'done', result: { folder: '/fake-core/export', files: [{ id: 101, path: '/fake-core/export/a - 101.md' }], failed: [] } });
  await closed.settle();
  assert.deepEqual([...closed.doc.querySelectorAll('.toast')].map(toast => toast.textContent), ['Saved 1 file to /fake-core/export.']);
});

test('the last choices are kept for the next export while the app runs', async () => {
  const first = await open([101]);
  first.pick('text');
  change(first.sheet.querySelector('input[name="export-names"]'), false);
  first.sheet.querySelector('[data-action="export"]').click();
  await first.settle();
  first.sheet.querySelector('[data-action="close"]').click();
  openExportSheet(first.app, [102]);
  const again = first.doc.querySelector('.sheet');
  assert.equal(again.querySelector('input[value="text"]').checked, true);
  assert.equal(again.querySelector('input[name="export-names"]').checked, false);
});

test('the reader\'s Export opens the sheet for the open recording', async () => {
  const { openReader } = await import('../reader/test-kit.mjs');
  const asked = [];
  const { reader } = await openReader({ hash: '#/rec/104', exportSheet: (app, ids) => asked.push(ids) });
  reader.querySelector('.reader-export').click();
  assert.deepEqual(asked, [[104]]);
});
