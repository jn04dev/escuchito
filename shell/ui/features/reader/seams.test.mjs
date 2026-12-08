import test from 'node:test';
import assert from 'node:assert/strict';
import { openReader, recordCalls } from './test-kit.mjs';
import { FakeEvent, keydown } from '../../testing/fake-dom.js';
import * as library from '../library/library.js';

// The speakers feature as L19 will fill it, recorded: each mount, update and unmount.
function speakersRecorder({ update = true } = {}) {
  const seen = [];
  return {
    seen,
    mountSpeakerRow(host, app, recording) {
      seen.push(['row', host.className, recording.id]);
      const region = { unmount: () => seen.push(['row unmount', recording.id]) };
      if (update) region.update = fresh => seen.push(['row update', fresh.id, fresh.speakers.map(s => s.name)]);
      return region;
    },
    mountTurnActions(host, app, recording, turn) {
      seen.push(['turn', host.dataset.turnActions, recording.id, turn.speaker?.id ?? null, turn.start_s]);
      return { unmount: () => seen.push(['turn unmount']) };
    },
  };
}

test('the reader leaves the speaker row its place, and gives each turn a place for its speaker actions (L19\'s seam)', async () => {
  const speakers = speakersRecorder();
  const { reader } = await openReader({ hash: '#/rec/101', speakers });
  assert.deepEqual(speakers.seen[0], ['row', 'reader-speakers', 101]);
  const turns = speakers.seen.filter(([kind]) => kind === 'turn');
  assert.equal(turns.length, reader.querySelectorAll('.turn').length);
  assert.deepEqual(turns[0], ['turn', '', 101, 1012, 0]);
  const order = [...reader.querySelector('.reader-body').children].map(node => node.className);
  assert.deepEqual(order, ['reader-states', 'reader-summary', 'reader-speakers', 'reader-transcript']);
});

test('a change in the library redraws the open recording and hands the speaker row the fresh recording; no change, no redraw', async () => {
  const speakers = speakersRecorder();
  const { reader, core, settle } = await openReader({ hash: '#/rec/101', speakers });
  const first = reader.querySelector('.turn');
  await core.call('library.retry_summary', { id: 102 });   // the library changed, not this recording
  await settle();
  assert.ok(reader.querySelector('.turn') === first, 'nothing changed, nothing redrawn');
  await core.call('speakers.name', { speaker_id: 1013, name: 'Nuevo Nombre' });
  await settle();
  assert.deepEqual(reader.querySelectorAll('.turn-speaker')[1].textContent, 'Nuevo Nombre');
  assert.deepEqual(speakers.seen.filter(([kind]) => kind === 'row update').at(-1), ['row update', 101, ['Ana Prueba', 'Leo Ejemplo', 'Nuevo Nombre']]);
  assert.ok(speakers.seen.some(([kind]) => kind === 'turn unmount'), 'the old turns\' actions are let go');
  assert.equal(speakers.seen.filter(([kind]) => kind === 'row unmount').length, 0, 'the row stays mounted');
});

test('the row is mounted once per recording opened, even with no update, and unmounted once when it closes (L19\'s seam)', async () => {
  const speakers = speakersRecorder({ update: false });
  const { core, settle, root, app } = await openReader({ hash: '#/rec/101', speakers });
  await core.call('speakers.name', { speaker_id: 1013, name: 'Otro Nombre' });
  await settle();
  assert.deepEqual(speakers.seen.filter(([kind]) => kind.startsWith('row')).map(([kind]) => kind), ['row']);
  app.router.navigate({ name: 'reader', id: 102, line: null });
  await settle();
  root.querySelector('.reader-close').click();
  assert.deepEqual(speakers.seen.filter(([kind]) => kind.startsWith('row')).map(([kind, , id]) => `${kind} ${id ?? ''}`.trim()),
    ['row 101', 'row unmount', 'row 102', 'row unmount']);
});

test('the real speakers feature: its row mounted once per recording, fresh after a change without a new mount, gone when the recording closes; an action beside each turn (L19\'s seam note)', async () => {
  const { reader, doc, core, app, root, settle } = await openReader({ hash: '#/rec/101' });
  const rows = () => [...doc.querySelectorAll('.speaker-row')];
  const names = () => [...reader.querySelectorAll('.reader-speakers .speaker-chip .speaker-name')].map(node => node.textContent);
  const first = rows()[0];
  assert.deepEqual(rows().map(row => row.dataset.recordingId), ['101']);
  assert.ok(first.parentElement === reader.querySelector('.reader-speakers'), 'in the place the reader leaves for it');
  assert.deepEqual(names(), ['Ana Prueba', 'Leo Ejemplo', 'Speaker 3']);
  const turns = reader.querySelectorAll('.turn').length;
  assert.ok(turns > 0);
  assert.equal(reader.querySelectorAll('.turn [data-turn-actions] .turn-move').length, turns, 'one move action beside each turn');
  await core.call('speakers.name', { speaker_id: 1013, name: 'Nuevo Nombre' });
  await settle();
  assert.ok(rows().length === 1 && rows()[0] === first, 'the same row, not mounted again');
  assert.deepEqual(names(), ['Ana Prueba', 'Leo Ejemplo', 'Nuevo Nombre']);
  assert.ok([...reader.querySelectorAll('.turn-speaker')].some(node => node.textContent === 'Nuevo Nombre'), 'the turns are drawn again with the name');
  assert.equal(reader.querySelectorAll('.turn-move').length, turns, 'the old turns\' actions are let go, the new ones mounted');
  app.router.navigate({ name: 'reader', id: 102, line: null });
  await settle();
  assert.deepEqual(rows().map(row => row.dataset.recordingId), ['102']);
  assert.ok(!doc.contains(first), 'the first recording\'s row is gone');
  root.querySelector('.reader-close').click();
  await settle();
  assert.equal(rows().length, 0);
});

test('a passage of L17\'s search results opens the reader at its line, with the player there and the speaker row in place (#/rec/<id>/<segment_id>:<start_s>)', async () => {
  const { reader, doc, env, app, settle } = await openReader({ overrides: { library } });
  const input = doc.querySelector('[data-slot="search"] input[data-search-input]');
  input.focus();
  input.value = 'lentil';
  input.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  keydown(input, 'Enter');
  await settle();
  const passage = doc.querySelector('[data-slot="recent"] .recording[data-id="101"] .passage[href="#/rec/101/1011%3A291"]');
  assert.ok(passage, 'the library links the passage in its route form');
  passage.dispatchEvent(new FakeEvent('click', { bubbles: true }));
  await settle();
  assert.equal(env.location.hash, '#/rec/101/1011%3A291');
  assert.deepEqual(app.router.current(), { name: 'reader', id: 101, line: '1011:291' });
  const marked = [...reader.querySelectorAll('[data-marked]')];
  assert.ok(marked.length > 0 && marked.every(piece => piece.dataset.line === '1011:291'), 'that line is marked');
  assert.match(reader.querySelector('.player-time').textContent, /^4:51 \//, 'the player is set at the line');
  assert.equal(reader.querySelector('.player-play').getAttribute('aria-label'), 'Play', 'and does not play by itself');
  assert.deepEqual([...doc.querySelectorAll('.speaker-row')].map(row => row.dataset.recordingId), ['101']);
  assert.ok(doc.querySelectorAll('[data-slot="recent"] .passage').length > 0, 'the results stay beside the reader');
});

test('Rename: the title in a field, saved through the core\'s rename_session, and shown once the core has renamed it (UI-12)', async () => {
  const calls = [];
  const { reader, doc, settle } = await openReader({ hash: '#/rec/101', wrap: recordCalls(calls) });
  reader.querySelector('.reader-rename').click();
  const sheet = doc.querySelector('.sheet');
  assert.equal(sheet.querySelector('.sheet-title').textContent, 'Rename recording');
  const field = sheet.querySelector('input');
  assert.equal(field.value, 'Planning the lentil recipe');
  const save = sheet.querySelector('[data-action="save"]');
  field.value = '   ';
  field.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  assert.equal(save.disabled, true, 'a blank title is not saved');
  field.value = '  Garden plans  ';
  field.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  save.click();
  await settle();
  assert.deepEqual(calls.filter(([method]) => method === 'command'), [['command', { kind: 'rename_session', payload: { session_id: 101, title: 'Garden plans' } }]]);
  assert.ok(!doc.querySelector('.sheet'), 'the sheet closed');
  assert.equal(reader.querySelector('.reader-title').textContent, 'Garden plans');
  assert.ok([...doc.querySelectorAll('.toast')].some(toast => toast.textContent === 'Renamed'));
});

test('"Renamed" follows the worker\'s result: a refusal ("error: ...") shows only the shell\'s failure, any other result is done', async () => {
  for (const [result, renamed] of [['error: FileExistsError: a file of that name exists', false], ['RenameResult(old_path=None, new_path=None)', true]]) {
    let emit = null;
    const wrap = core => ({ ...core,
      on: (name, fn) => { if (name === 'command_result') emit = fn; return core.on(name, fn); },
      call: (method, params) => (method === 'command' ? Promise.resolve({ command_id: 77 }) : core.call(method, params)) });
    const { reader, doc, settle } = await openReader({ hash: '#/rec/101', wrap });
    reader.querySelector('.reader-rename').click();
    doc.querySelector('.sheet [data-action="save"]').click();
    await settle();
    emit({ id: 77, done_at: '2026-11-20T15:41:00-07:00', result });
    await settle();
    const words = [...doc.querySelectorAll('.toast')].map(toast => toast.textContent);
    assert.equal(words.includes('Renamed'), renamed, result);
    assert.equal(words.some(text => text.startsWith('An action did not finish')), !renamed, result);
  }
});
