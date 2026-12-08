// Import (UI-12): audio files by the picker or dropped on the window, sent to the core as
// ingest_paths, as 0.2.10 did (app.js `importFiles`, its `tauri://drag-drop` listener), and a
// duplicate import named in a toast (warning row W10, PD-9 option 3). The drop reaches the
// page as the shell's own window events, through `app.onWindowEvent`.
import test from 'node:test';
import assert from 'node:assert/strict';
import { startPendant, text } from '../../testing/pendant-window.js';

function picker(answer) {
  const asked = [];
  return { asked, native: { choose_files: args => { asked.push(args ?? null); if (answer instanceof Error) throw answer.message; return answer; } } };
}
const ingests = w => w.core.pendant.calls.filter(([method, params]) => method === 'command' && params.kind === 'ingest_paths').map(([, params]) => params.payload);
const toasts = w => [...w.doc.querySelectorAll('.toast')].map(text);
const drop = (w, name, payload) => w.env.__TAURI__.event.emit(name, payload);

test('Import audio opens the picker and sends what was chosen to the core', async () => {
  const chosen = picker(['/fake/notes one.wav', '/fake/notes two.m4a']);
  const w = await startPendant({ native: chosen.native });
  await w.press('import');
  assert.equal(chosen.asked.length, 1);
  assert.deepEqual(ingests(w), [{ paths: ['/fake/notes one.wav', '/fake/notes two.m4a'] }]);
  assert.ok(toasts(w).includes('Import requested.'), toasts(w).join(' | '));
});

test('a picker closed with nothing chosen sends nothing', async () => {
  const chosen = picker([]);
  const w = await startPendant({ native: chosen.native });
  await w.press('import');
  assert.deepEqual(ingests(w), []);
  assert.deepEqual(toasts(w), []);
});

test('a choice the picker refuses shows its words, and nothing is sent', async () => {
  const chosen = picker(new Error('Choose WAV, MP3, M4A, FLAC, Ogg/Opus or AIFF audio files.'));
  const w = await startPendant({ native: chosen.native });
  await w.press('import');
  assert.deepEqual(ingests(w), []);
  assert.match(text(w.find('.toast-error')), /Choose WAV, MP3, M4A, FLAC, Ogg\/Opus or AIFF audio files\./);
});

test('before consent nothing is imported and the toast says why (W16)', async () => {
  const chosen = picker(['/fake/a.wav']);
  const w = await startPendant({ core: { settings: { consent_accepted: false } }, native: chosen.native });
  await w.press('import');
  assert.equal(chosen.asked.length, 0, 'the picker does not open');
  await drop(w, 'tauri://drag-drop', { paths: ['/fake/a.wav'] });
  await w.settle();
  assert.deepEqual(ingests(w), []);
  assert.match(text(w.find('.toast-error')), /Accept consent in setup before importing/);
});

test('a file dragged over the window shows where to drop it, and dropped, is imported', async () => {
  const w = await startPendant();
  const overlay = () => w.find('[data-drop-overlay]');
  assert.equal(overlay().hidden, true);
  await drop(w, 'tauri://drag-enter', { paths: ['/fake/a.wav'] });
  await w.settle();
  assert.equal(overlay().hidden, false);
  assert.match(text(overlay()), /Drop audio files to import them/);
  await drop(w, 'tauri://drag-leave', null);
  await w.settle();
  assert.equal(overlay().hidden, true);
  await drop(w, 'tauri://drag-enter', { paths: ['/fake/a.wav'] });
  await drop(w, 'tauri://drag-drop', { paths: ['/fake/fixture.wav'] });
  await w.settle();
  assert.equal(overlay().hidden, true);
  assert.deepEqual(ingests(w), [{ paths: ['/fake/fixture.wav'] }]);
  assert.ok(toasts(w).includes('Import requested.'));
});

test('a drop with no files does nothing', async () => {
  const w = await startPendant();
  await drop(w, 'tauri://drag-drop', { paths: [] });
  await w.settle();
  assert.deepEqual(ingests(w), []);
});

test('a file already imported is named in a toast (W10)', async () => {
  const w = await startPendant();
  w.core.pendant.push('event', { id: 41, kind: 'duplicate_ingest', payload: { sha256: 'ab'.repeat(32), original_name: 'notes one.wav' }, created_at: '2026-11-20T15:41:00-07:00' });
  await w.settle();
  assert.ok(toasts(w).includes('Already imported: notes one.wav. Nothing new was added.'), toasts(w).join(' | '));
});

test('import speaks Spanish', async () => {
  const w = await startPendant({ core: { settings: { language: 'es' } }, native: picker(['/fake/a.wav']).native });
  assert.equal(w.find('[data-action="import"]').getAttribute('aria-label'), 'Importar audio');
  await w.press('import');
  assert.ok(toasts(w).includes('Importación solicitada.'));
  w.core.pendant.push('event', { id: 42, kind: 'duplicate_ingest', payload: { sha256: 'cd'.repeat(32), original_name: 'a.wav' } });
  await w.settle();
  assert.ok(toasts(w).includes('Ya se importó: a.wav. No se añadió nada nuevo.'), toasts(w).join(' | '));
});
