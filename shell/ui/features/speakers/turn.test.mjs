import test from 'node:test';
import assert from 'node:assert/strict';
import { startSpeakers, text } from './speakers-harness.mjs';
import { mountTurnActions } from './speakers.js';

async function turnActions(started, id, pick = rows => rows[0], view = null) {
  const recording = view ?? await started.core.call('library.recording', { id });
  const turn = pick(recording.rows.filter(row => row.type === 'line'));
  const host = started.doc.createElement('div');
  started.doc.body.append(host);
  const region = mountTurnActions(host, started.app, recording, turn);
  return { host, region, recording, turn };
}
const targets = doc => [...doc.querySelectorAll('.popover .menu-item')].map(item => [item.dataset.id, text(item)]);

test('a turn moves to another speaker of its recording, and only that turn (SPK-7, SAT-10)', async () => {
  const started = await startSpeakers({ home: false });
  const { doc, core, settle } = started;
  const { host, turn } = await turnActions(started, 101);
  const button = host.querySelector('.turn-move');
  assert.equal(button.getAttribute('aria-label'), `Move this turn of ${turn.speaker.name} to another speaker`);
  button.click();
  const others = (await core.call('library.recording', { id: 101 })).speakers.filter(s => s.id !== turn.speaker.id);
  assert.deepEqual(targets(doc), others.map(s => [`to:${s.id}`, `Move to ${s.name ?? `Speaker ${s.label}`}`]));
  const before = (await core.call('library.recording', { id: 101 })).rows.filter(row => row.type === 'line');
  doc.querySelector(`.popover [data-id="to:${others[1].id}"]`).click();
  await settle();
  const after = (await core.call('library.recording', { id: 101 })).rows.filter(row => row.type === 'line');
  assert.equal(after.find(row => row.start_s === turn.start_s).speaker.id, others[1].id);
  assert.deepEqual(after.filter(row => row.start_s !== turn.start_s).map(row => row.speaker.id),
    before.filter(row => row.start_s !== turn.start_s).map(row => row.speaker.id), 'every other turn stays');
});

test('the move can be undone from the row straight after (SAT-10)', async () => {
  const started = await startSpeakers({ home: false });
  const { doc, core, settle, openRow } = started;
  const { host: row } = await openRow(101);
  const { host, turn } = await turnActions(started, 101);
  host.querySelector('.turn-move').click();
  doc.querySelector('.popover .menu-item').click();
  await settle();
  assert.equal(text(row.querySelector('.speaker-undo')), 'Undo move');
  row.querySelector('.speaker-undo').click();
  await settle();
  const back = (await core.call('library.recording', { id: 101 })).rows.find(row => row.start_s === turn.start_s);
  assert.equal(back.speaker.id, turn.speaker.id);
});

test('a turn whose recording has one speaker, is in Deleted, or whose line has no speaker, has nothing to move', async () => {
  const started = await startSpeakers({ home: false });
  const full = await started.core.call('library.recording', { id: 101 });
  const [only] = full.speakers;
  const ref = { id: only.id, label: only.label, name: only.name, person_id: only.person_id };
  const one = { ...full, speakers: [only], rows: full.rows.map(row => (row.type === 'line' ? { ...row, speaker: ref } : row)) };
  assert.equal((await turnActions(started, 101, rows => rows[0], one)).host.querySelector('button') === null, true)
  assert.equal((await turnActions(started, 199)).host.querySelector('button') === null, true)
  assert.equal((await turnActions(started, 101, rows => ({ ...rows[0], speaker: null }))).host.querySelector('button') === null, true);
});

test('the speakers it offers are those of the newest read: a merge made in the row is followed', async () => {
  const started = await startSpeakers({ home: false });
  const { doc, settle, openRow } = started;
  const { host: row } = await openRow(102);
  const { host, turn } = await turnActions(started, 102, rows => rows.find(r => r.speaker.id === 1021));
  row.querySelector('.speaker-chip[data-label="3"] .speaker-actions').click();
  doc.querySelector('.popover [data-id="merge:1022"]').click();
  await settle();
  host.querySelector('.turn-move').click();
  assert.equal(turn.speaker.id, 1021);
  assert.deepEqual(targets(doc).map(([id]) => id), ['to:1022', 'to:1024']);
});

// One line of two speakers, as the core gives it (library/body.py): its main speaker `main`, and
// a piece for each speaker's stretch of it.
function mixedLine(view, main, pieces) {
  const ref = s => ({ id: s.id, label: s.label, name: s.name, person_id: s.person_id });
  const [line, ...rest] = view.rows.filter(row => row.type === 'line');
  let at = line.start_s;
  const parts = pieces.map(([s, length], n) => {
    const piece = { segment_id: line.segment_id, start_s: at, end_s: n === pieces.length - 1 ? line.end_s : at + length, text: 'Una parte.', speaker: ref(s) };
    at = piece.end_s;
    return piece;
  });
  return { ...view, rows: [{ ...line, speaker: ref(main), pieces: parts }, ...rest] };
}
const moveSent = sent => ({ handlers: { 'speakers.move_turn': params => { sent.push(params); return { session_id: params.session_id, undo: 'move_turn' }; } } });

test('the first piece of a two-speaker line moves from its own speaker, not the line\'s main one', async () => {
  const sent = [];
  const started = await startSpeakers({ home: false, core: moveSent(sent) });
  const full = await started.core.call('library.recording', { id: 101 });
  const [a, b] = full.speakers;
  const view = mixedLine(full, b, [[a, 2], [b]]);
  const { host, turn } = await turnActions(started, 101, rows => rows[0].pieces[0], view);
  assert.equal(turn.speaker.id, a.id);
  host.querySelector('.turn-move').click();
  const offered = targets(started.doc).map(([id]) => id);
  assert.equal(offered.includes(`to:${b.id}`), true, 'the line\'s main speaker is offered');
  assert.equal(offered.includes(`to:${a.id}`), false, 'the piece\'s own speaker is not');
  started.doc.querySelector(`.popover [data-id="to:${b.id}"]`).click();
  await started.settle();
  assert.deepEqual(sent.map(({ speaker_id, start_s, end_s, to_speaker_id }) => [speaker_id, start_s, end_s, to_speaker_id]),
    [[a.id, turn.start_s, turn.start_s + 2, b.id]]);
});

test('a later piece follows a merge made since: it moves from the speaker merged into', async () => {
  const sent = [];
  const started = await startSpeakers({ home: false, core: moveSent(sent) });
  const full = await started.core.call('library.recording', { id: 101 });
  const [a, b, c] = full.speakers;
  const before = mixedLine(full, b, [[a, 2], [b]]);
  const merged = mixedLine({ ...full, speakers: [a, c] }, c, [[a, 2], [c]]);
  await started.openRow(101, { recording: merged });
  const { host } = await turnActions(started, 101, rows => rows[0].pieces[1], before);
  host.querySelector('.turn-move').click();
  assert.deepEqual(targets(started.doc).map(([id]) => id), [`to:${a.id}`]);
  started.doc.querySelector(`.popover [data-id="to:${a.id}"]`).click();
  await started.settle();
  assert.deepEqual(sent.map(({ speaker_id, to_speaker_id }) => [speaker_id, to_speaker_id]), [[c.id, a.id]]);
});

test('a run of rows follows a merge made since, as a single row does', async () => {
  const started = await startSpeakers({ home: false });
  const { doc, settle, openRow } = started;
  const { host: row } = await openRow(102);
  const run = rows => { const own = rows.filter(r => r.speaker.id === 1022); return { start_s: own[0].start_s, end_s: own[1].end_s, speaker: own[0].speaker }; };
  const { host } = await turnActions(started, 102, run);
  row.querySelector('.speaker-chip[data-label="2"] .speaker-actions').click();
  doc.querySelector('.popover [data-id="merge:1021"]').click();
  await settle();
  host.querySelector('.turn-move').click();
  assert.deepEqual(targets(doc).map(([id]) => id), ['to:1023', 'to:1024']);
});
