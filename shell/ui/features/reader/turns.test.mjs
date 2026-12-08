import test from 'node:test';
import assert from 'node:assert/strict';
import { blocksOf, copyText, lineKey, parseLineKey, unlabelledParts } from './turns.js';

const ana = { id: 11, label: 1, name: 'Ana Prueba', person_id: 1 };
const two = { id: 12, label: 2, name: null, person_id: null };
const piece = (segment_id, start_s, text, speaker) => ({ segment_id, start_s, end_s: start_s + 4, text, speaker });
const line = (segment_id, start_s, pieces) => ({ type: 'line', segment_id, start_s, end_s: start_s + 9, text: pieces.map(p => p.text).join(' '), speaker: pieces[0].speaker, pieces });

const summarise = blocks => blocks.map(block => (block.kind === 'turn'
  ? `turn ${block.speaker === null ? '-' : block.speaker.id ?? 'unknown'} @${block.start_s}: ${block.items.map(item => (item.kind === 'piece' ? item.text : `[${item.row.type}]`)).join(' | ')}`
  : `notice ${block.row.type}`));

test('pieces of one speaker in a row are one turn; a change of speaker starts the next (as the plain-text export, export_service._turns)', () => {
  const rows = [
    line(1, 0, [piece(1, 0, 'First words.', ana), piece(1, 4, 'Then hers.', two)]),
    line(1, 9, [piece(1, 9, 'Still hers.', two)]),
    line(1, 18, [piece(1, 18, 'Back to Ana.', ana)]),
  ];
  assert.deepEqual(summarise(blocksOf(rows)), [
    'turn 11 @0: First words.',
    'turn 12 @4: Then hers. | Still hers.',
    'turn 11 @18: Back to Ana.',
  ]);
});

test('a gap ends a turn (a pause, a source switch, a part withheld, failed or cut short) and shows as a notice; a marker does not end it', () => {
  const rows = [
    line(1, 0, [piece(1, 0, 'One.', ana)]),
    { type: 'marked', segment_id: 1, at_s: 5, wall_clock: '2026-11-13T10:00:05', text: '[MARKED 10:00:05]' },
    line(1, 9, [piece(1, 9, 'Two.', ana)]),
    { type: 'paused', text: '[PAUSED]' },
    line(2, 20, [piece(2, 20, 'Three.', ana)]),
    { type: 'failed', segment_id: 3, at_s: 30, text: '[TRANSCRIPTION FAILED (audio retained)]' },
  ];
  assert.deepEqual(summarise(blocksOf(rows)), [
    'turn 11 @0: One. | [marked] | Two.',
    'notice paused',
    'turn 11 @20: Three.',
    'notice failed',
  ]);
});

test('with no speakers each line is a turn of its own with no name; in a recording with speakers a line nobody holds is under the unknown speaker', () => {
  const plain = [line(1, 0, [piece(1, 0, 'A.', null)]), line(1, 9, [piece(1, 9, 'B.', null)])];
  assert.deepEqual(summarise(blocksOf(plain)), ['turn - @0: A.', 'turn - @9: B.']);
  const mixed = [line(1, 0, [piece(1, 0, 'A.', ana)]), line(1, 9, [piece(1, 9, 'B.', null)]), line(1, 18, [piece(1, 18, 'C.', null)])];
  assert.deepEqual(summarise(blocksOf(mixed)), ['turn 11 @0: A.', 'turn unknown @9: B. | C.']);
});

test('a piece with no words is skipped, and a block keeps each piece\'s line, so a line can be found and marked', () => {
  const rows = [line(4, 12.5, [piece(4, 12.5, '  ', ana), piece(4, 14, 'Words.', ana)])];
  const [turn] = blocksOf(rows);
  assert.equal(turn.items.length, 1);
  assert.equal(turn.items[0].line, '4:12.5');
  assert.equal(turn.start_s, 14);
});

test('a line is named by its part and its start on the session clock, and the name reads back', () => {
  assert.equal(lineKey({ segment_id: 1903, start_s: 121.4 }), '1903:121.4');
  assert.deepEqual(parseLineKey('1903:121.4'), { segment_id: 1903, start_s: 121.4 });
  assert.equal(parseLineKey('nonsense'), null);
  assert.equal(parseLineKey(null), null);
});

test('on a recording whose speakers are ready, a part where no line has a speaker is named, and the notice comes before its first turn (ruling R34-1)', () => {
  const rows = [
    line(1, 0, [piece(1, 0, 'Labelled.', ana)]),
    line(2, 60, [piece(2, 60, 'Retried part.', null)]),
    line(2, 70, [piece(2, 70, 'Still no one.', null)]),
  ];
  const recording = { speakers_status: 'ready', rows };
  assert.deepEqual([...unlabelledParts(recording)], [2]);
  assert.deepEqual([...unlabelledParts({ ...recording, speakers_status: 'pending' })], []);
  assert.deepEqual([...unlabelledParts({ speakers_status: 'ready', rows: [line(1, 0, [piece(1, 0, 'A.', null)])] })], [], 'no speaker anywhere: the recording has none, not a part');
  assert.deepEqual(summarise(blocksOf(rows, { unlabelled: unlabelledParts(recording) })), [
    'turn 11 @0: Labelled.',
    'notice no_speakers',
    'turn unknown @60: Retried part. | Still no one.',
  ]);
});

test('Copy transcript is every turn with its speaker\'s name, speech only, as the plain-text export with names on and no times', () => {
  const rows = [
    line(1, 0, [piece(1, 0, 'Hello  there.', ana)]),
    { type: 'marked', segment_id: 1, at_s: 3, wall_clock: '2026-11-13T10:00:03', text: '[MARKED 10:00:03]' },
    line(1, 9, [piece(1, 9, 'Yes.', two)]),
    { type: 'paused', text: '[PAUSED]' },
  ];
  const label = speaker => speaker.name ?? `Speaker ${speaker.label}`;
  assert.equal(copyText(blocksOf(rows), { label }), 'Ana Prueba\nHello there.\n\nSpeaker 2\nYes.\n');
  const plain = [line(1, 0, [piece(1, 0, 'A.', null)]), line(1, 9, [piece(1, 9, 'B.', null)])];
  assert.equal(copyText(blocksOf(plain), { label }), 'A.\n\nB.\n');
});

test('a turn of one line names its part (segment_id), for the speakers feature\'s move of that line; a turn of several lines does not', () => {
  const rows = [
    line(7, 0, [piece(7, 0, 'One line.', ana)]),
    line(7, 9, [piece(7, 9, 'Two', two)]), line(8, 18, [piece(8, 18, 'lines.', two)]),
  ];
  const [one, run] = blocksOf(rows);
  assert.deepEqual([one.segment_id, one.start_s, one.end_s], [7, 0, 4]);
  assert.equal('segment_id' in run, false);
  assert.deepEqual([run.start_s, run.end_s], [9, 22]);
});
