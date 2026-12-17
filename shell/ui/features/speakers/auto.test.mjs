// An auto-matched speaker (v1.3; core speakers/auto_match.py): the reader shows "Auto-matched"
// with Undo and Keep under its chip. Undo takes the name away (and the core remembers "not
// them"); Keep confirms it. Each is an edit the recording's Undo can revert. In the synthetic
// data, speaker 2 of recording 112 is auto-matched.
import test from 'node:test';
import assert from 'node:assert/strict';
import { startSpeakers, text } from './speakers-harness.mjs';

const chipOf = (host, label) => host.querySelector(`.speaker-chip[data-label="${label}"]`);
const autoLines = host => [...host.querySelectorAll('.speaker-auto')];

test('an auto-matched speaker shows "Auto-matched" with Undo and Keep, and others do not', async () => {
  const { openRow } = await startSpeakers({ home: false });
  const { host } = await openRow(112);
  assert.equal(autoLines(host).length, 1);
  const line = chipOf(host, 2).querySelector('.speaker-auto');
  assert.equal(text(line.querySelector('.speaker-auto-text')), 'Auto-matched');
  assert.match(line.querySelector('.speaker-auto-text').getAttribute('title'), /Undo if it is someone else/);
  assert.deepEqual([...line.querySelectorAll('button')].map(text), ['Undo', 'Keep']);
  assert.equal(chipOf(host, 1).querySelector('.speaker-auto'), null);
});

test('Undo takes the name away in one click, and the recording\'s Undo brings it back', async () => {
  const { openRow, core, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(112);
  const named = text(chipOf(host, 2).querySelector('.speaker-name'));
  chipOf(host, 2).querySelector('.speaker-auto [data-answer="undo"]').click();
  await settle();
  assert.equal(text(chipOf(host, 2).querySelector('.speaker-name')), 'Speaker 2');
  assert.deepEqual(autoLines(host), []);
  assert.equal((await core.call('library.recording', { id: 112 })).speakers[1].person_id, null);
  assert.equal(text(host.querySelector('.speaker-undo')), 'Undo removing the match');
  host.querySelector('.speaker-undo').click();
  await settle();
  assert.equal(text(chipOf(host, 2).querySelector('.speaker-name')), named);
  assert.equal(autoLines(host).length, 1);
});

test('Keep confirms the match: the name stays and "Auto-matched" goes', async () => {
  const { openRow, core, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(112);
  const named = text(chipOf(host, 2).querySelector('.speaker-name'));
  chipOf(host, 2).querySelector('.speaker-auto [data-answer="keep"]').click();
  await settle();
  assert.equal(text(chipOf(host, 2).querySelector('.speaker-name')), named);
  assert.deepEqual(autoLines(host), []);
  const view = await core.call('library.recording', { id: 112 });
  assert.equal(view.speakers[1].auto, false);
  assert.equal(text(host.querySelector('.speaker-undo')), 'Undo keeping the match');
});

test('the core refuses an answer for a speaker that is not auto-matched', async () => {
  const { core } = await startSpeakers({ home: false });
  await assert.rejects(core.call('speakers.auto', { speaker_id: 1121, answer: 'undo' }), /not auto-matched/);
  await assert.rejects(core.call('speakers.auto', { speaker_id: 1122, answer: 'yes' }), /answer must be/);
});
