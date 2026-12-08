import test from 'node:test';
import assert from 'node:assert/strict';
import { openReader, recordCalls } from './test-kit.mjs';
import { currentRecording, openRecording } from './reader.js';

test('the reader opens a recording on its route: its title, and its turns with each speaker\'s name or number and time (UI-6)', async () => {
  const { reader, text, root } = await openReader({ hash: '#/rec/101' });
  assert.equal(root.hasAttribute('data-reader-open'), true);
  assert.deepEqual(text('.reader-title'), ['Planning the lentil recipe']);
  assert.deepEqual(text('.turn-speaker').slice(0, 3), ['Leo Ejemplo', 'Speaker 3', 'Ana Prueba']);
  assert.deepEqual(text('.turn-time').slice(0, 3), ['0:00', '1:12', '2:25']);
  assert.equal(reader.querySelector('.turn-text').textContent, 'Let us check the lentil recipe again at the weekend.');
  assert.equal(currentRecording(), 101);
});

test('each recording says when it was recorded and imported, and whose clock the time is (LIB-7)', async () => {
  const live = await openReader({ hash: '#/rec/101' });
  assert.deepEqual(live.text('.reader-date'), ['Recorded Friday 20 November 2026, 07:45, by the Mac’s clock']);
  const pendant = await openReader({ hash: '#/rec/108' });
  assert.deepEqual(pendant.text('.reader-date'), [
    'Recorded Sunday 15 November 2026, 10:30, by the pendant’s clock, which can be wrong',
    'Imported Sunday 15 November 2026, 11:05',
  ]);
  const imported = await openReader({ hash: '#/rec/107' });
  assert.deepEqual(imported.text('.reader-date'), ['Imported Monday 16 November 2026, 19:05. When it was recorded is not known.']);
});

test('in Spanish the dates, the speaker numbers and the times are the app\'s language', async () => {
  const { text } = await openReader({ hash: '#/rec/101', core: { settings: { language: 'es' } } });
  assert.deepEqual(text('.reader-date'), ['Grabada el viernes 20 de noviembre de 2026, 07:45, con el reloj del Mac']);
  assert.equal(text('.turn-speaker')[1], 'Hablante 3');
});

test('another feature opens a recording at a line through the route, and closing the reader returns to where it was', async () => {
  const { app, root } = await openReader({ hash: '#/search/lentil' });
  openRecording(app, 104, { line: { segment_id: 1041, start_s: 0 } });
  assert.deepEqual(app.router.current(), { name: 'reader', id: 104, line: '1041:0' });
  openRecording(app, 104, { line: '1041:12.5' });
  assert.equal(app.router.current().line, '1041:12.5');
  root.querySelector('.reader-close').click();
  assert.deepEqual(app.router.current(), { name: 'search', text: 'lentil' });
  assert.equal(currentRecording(), null);
});

test('every non-speech row is shown, in words, where it was published (SAT-33, LIB-4)', async () => {
  const { reader } = await openReader({ hash: '#/rec/190' });
  const notices = [...reader.querySelectorAll('[data-row]')].map(node => `${node.dataset.row}: ${node.textContent}`);
  assert.deepEqual(notices, [
    'marked: Marker at 10:00:50',
    'quarantined: Set aside, not transcribedno speech found · 30 s · its audio is no longer kept',
    'paused: Paused',
    'source: The source changed to the pendant',
    'incomplete: This part stopped earlythe pendant disconnected early',
    'discarded: Discarded, not transcribedtoo short to transcribe · 0.4 s · its audio was not kept',
    'failed: This part could not be transcribed. Its audio is kept.Retry',
  ]);
  // The marker is inside the turn it falls in; the other six stand between turns.
  assert.ok(reader.querySelector('[data-row="marked"]').closest('.turn'));
  assert.ok(!reader.querySelector('[data-row="paused"]').closest('.turn'));
});

test('in Spanish each non-speech row reads in Spanish; the core\'s own reasons stay as it wrote them', async () => {
  const { reader } = await openReader({ hash: '#/rec/190', core: { settings: { language: 'es' } } });
  const words = selector => reader.querySelector(selector).textContent;
  assert.equal(words('[data-row="marked"]'), 'Marca a las 10:00:50');
  assert.equal(words('[data-row="source"]'), 'La fuente cambió al colgante');
  assert.equal(words('[data-row="paused"]'), 'En pausa');
  assert.equal(words('[data-row="failed"] .notice-label'), 'Esta parte no se pudo transcribir. Su audio se conserva.');
});

test('a failed part has Retry, through library.retry_part; it says the part comes back as its own recording (UI-12, W15)', async () => {
  const calls = [];
  const { reader, doc, settle } = await openReader({ hash: '#/rec/190', wrap: recordCalls(calls) });
  const retry = reader.querySelector('[data-row="failed"] button');
  retry.click();
  assert.equal(retry.disabled, true);
  await settle();
  assert.deepEqual(calls.filter(([method]) => method === 'library.retry_part'), [['library.retry_part', { segment_id: 1905 }]]);
  assert.match(doc.querySelector('.toast').textContent, /^Trying this part again\. Once it is transcribed it arrives as a recording of its own\./);
});

test('on a recording whose speakers are labelled, a part with no speaker on any line says so (L11 deferred row 9, ruling R34-1)', async () => {
  const fakeCore = (await import('../../testing/fake-core.js')).createFakeCore({ schedule: fn => setTimeout(fn, 0) });
  const r = fakeCore.data.recordings.find(one => one.id === 104);
  r.segments[1].status = 'transcribed';
  r.lines.push({ segment_id: 1042, start_s: 900, end_s: 908, text: 'A retried part, read again.', speaker_id: null });
  const { reader } = await openReader({ hash: '#/rec/104', fakeCore });
  const notice = reader.querySelector('[data-row="no_speakers"]');
  assert.equal(notice.textContent, 'No speakers were found for this part.');
  const shown = [...reader.querySelector('.reader-transcript').children];
  assert.equal(shown[shown.indexOf(notice) + 1].querySelector('.turn-text').textContent, 'A retried part, read again.');
  assert.equal(reader.querySelectorAll('[data-row="no_speakers"]').length, 1);
});

test('the open recording gone to the Trash while it plays: the reader says it could not be opened, with no text, no player and no sound', async () => {
  const { reader, audio, core, settle } = await openReader({ hash: '#/rec/111' });
  reader.querySelector('.player-play').click();
  assert.ok(audio.some(one => !one.paused), 'playing before');
  await core.call('transcripts.review', { id: 111, action: 'delete' });
  await core.call('transcripts.empty_deleted');
  await settle();
  assert.ok(reader.querySelector('[data-state="missing"]'), 'the missing state');
  assert.equal(reader.querySelectorAll('.turn').length, 0);
  assert.ok(!reader.querySelector('.player'), 'no player');
  assert.equal(audio.filter(one => !one.paused).length, 0, 'no sound');
  assert.equal(currentRecording(), null);
});

test('a refresh refused because the core stopped keeps the recording drawn (the shell\'s banner says the core stopped)', async () => {
  const { NOT_RUNNING } = await import('../../testing/fake-core.js');
  let stopped = false;
  const wrap = core => ({ ...core, call: (method, params) => (stopped && method === 'library.recording' ? Promise.reject(new Error(NOT_RUNNING)) : core.call(method, params)) });
  const { reader, core, settle } = await openReader({ hash: '#/rec/111', wrap });
  const turns = reader.querySelectorAll('.turn').length;
  stopped = true;
  await core.call('library.retry_summary', { id: 102 });   // pushes library_changed
  await settle();
  assert.ok(!reader.querySelector('[data-state="missing"]'), 'no missing state');
  assert.equal(reader.querySelectorAll('.turn').length, turns);
  assert.ok(reader.querySelector('.player'), 'the player stays');
  assert.equal(currentRecording(), 111);
});

test('the reader header places a Delete button right next to Edit/Rename; clicking it deletes, stops playback, closes the reader, and offers Undo', async () => {
  const { reader, doc, app, core, audio, settle } = await openReader({ hash: '#/rec/111' });
  const barButtons = [...reader.querySelectorAll('.reader-bar > button')].filter(b => !b.hidden);
  assert.deepEqual(barButtons.map(b => b.dataset.action || b.className.split(' ').at(-1)), ['reader-rename', 'delete', 'reader-close']);
  const deleteBtn = reader.querySelector('.reader-delete');
  assert.equal(deleteBtn.getAttribute('aria-label'), 'Delete');
  assert.equal(deleteBtn.disabled, false);

  reader.querySelector('.player-play').click();
  assert.ok(audio.some(one => !one.paused), 'playing before delete');

  deleteBtn.click();
  await settle();
  assert.equal(core.data.recordings.find(r => r.id === 111).deleted, true);
  assert.equal(currentRecording(), null, 'reader closed after delete');
  assert.equal(app.router.current().name, 'home');
  assert.equal(audio.filter(one => !one.paused).length, 0, 'playback stopped');

  const toast = doc.querySelector('.toast');
  assert.equal(toast.querySelector('.toast-text').textContent, '1 recording moved to Deleted.');
  toast.querySelector('button[data-action="undo"]').click();
  await settle();
  assert.equal(core.data.recordings.find(r => r.id === 111).deleted, false);
  assert.equal([...doc.querySelectorAll('.toast .toast-text')].at(-1).textContent, '1 recording restored.');
});

test('the reader header disables Delete while a recording is in progress and swaps to Restore when viewing a deleted recording', async () => {
  const { createFakeCore } = await import('../../testing/fake-core.js');
  const view = await createFakeCore({ schedule: fn => fn() }).call('library.recording', { id: 112 });
  const working = await openReader({
    hash: '#/rec/112',
    core: { handlers: { 'library.recording': () => ({ ...structuredClone(view), status: 'ended' }) } },
  });
  const deleteBtn = working.reader.querySelector('.reader-delete');
  assert.equal(deleteBtn.hidden, false);
  assert.equal(deleteBtn.disabled, true);
  assert.match(deleteBtn.getAttribute('title'), /still in progress/i);

  const deleted = await openReader({ hash: '#/rec/106' });
  assert.equal(deleted.reader.querySelector('.reader-rename').hidden, true);
  assert.equal(deleted.reader.querySelector('.reader-delete').hidden, true);
  const restoreBtn = deleted.reader.querySelector('.reader-restore');
  assert.equal(restoreBtn.hidden, false);
  restoreBtn.click();
  await deleted.settle();
  assert.equal(deleted.core.data.recordings.find(r => r.id === 106).deleted, false);
  assert.equal(deleted.reader.querySelector('.reader-delete').hidden, false);
  assert.equal(deleted.reader.querySelector('.reader-restore').hidden, true);
});
