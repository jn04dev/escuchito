import test from 'node:test';
import assert from 'node:assert/strict';
import { startSpeakers, text } from './speakers-harness.mjs';
import en from '../../i18n/speakers.en.js';
import es from '../../i18n/speakers.es.js';

test('a recording whose speaker step failed says "Speakers unavailable", and Retry queues it again (SPK-1)', async () => {
  const { openRow, core, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(103);
  assert.match(text(host.querySelector('.speaker-state')), /^Speakers unavailable/);
  host.querySelector('.speaker-state button').click();
  await settle();
  assert.equal((await core.call('library.recording', { id: 103 })).speakers_status, 'pending');
  assert.doesNotMatch(text(host), /Speakers unavailable/);
});

// Each state a recording with no speaker chips can be in (store.py's statuses, audio_view.py's
// reasons), and the one plain line the row shows for it.
const PLAIN = [
  ['labelling', { speakers_status: 'pending' }, 'Telling the speakers apart…'],
  ['a job running', { speakers_status: 'running' }, 'Telling the speakers apart…'],
  ['too little speech for the step', { speakers_status: 'none' }, 'Too little speech to tell the speakers apart.'],
  ['never kept audio (SPK-13)', { speakers_status: 'no_audio', speakers_reason: 'no_audio', audio: { state: 'never', player: false, files: [] } }, 'No speakers: the audio of this recording was not kept.'],
  ['audio expired before labelling', { speakers_status: 'no_audio', speakers_reason: 'no_audio', audio: { state: 'expired', player: false, files: [] } }, 'No speakers: the audio expired before the speakers were labelled.'],
  ['expired, not decided', { speakers_status: null, speakers_reason: 'expired', audio: { state: 'expired', player: false, files: [] } }, 'No speakers: the audio expired before the speakers were labelled.'],
  ['audio not kept yet', { speakers_status: null, speakers_reason: null, audio: { state: 'pending', player: false, files: [] } }, 'The speakers are labelled once the audio is kept.'],
  ['ready, and no speaker found (L11 row 8)', { speakers_status: 'ready', speakers: [] }, 'No speakers were found in this recording.'],
];

test('a recording with no speakers says plainly why, in one line, with no empty row (SPK-13, L11 row 8)', async () => {
  const { openRow, core } = await startSpeakers({ home: false });
  const base = await core.call('library.recording', { id: 113 });
  for (const [name, change, words] of PLAIN) {
    const { host } = await openRow(113, { recording: { ...base, speakers: [], speakers_reason: null, ...change } });
    assert.equal(text(host.querySelector('.speaker-state')), words, name);
    assert.equal(host.querySelectorAll('.speaker-chip').length, 0, name);
    assert.equal(host.querySelectorAll('.speaker-state button').length, 0, `${name}: nothing to retry`);
  }
});

test('a failed step in Deleted offers no Retry: the core edits nothing in Deleted', async () => {
  const { openRow, core } = await startSpeakers({ home: false });
  const view = await core.call('library.recording', { id: 103 });
  const { host } = await openRow(103, { recording: { ...view, deleted: true } });
  assert.equal(text(host.querySelector('.speaker-state')), 'Speakers unavailable.');
  assert.equal(host.querySelectorAll('.speaker-state button').length, 0);
});

test('every plain line is in Spanish too', async () => {
  const { openRow, core, settle } = await startSpeakers({ home: false, settings: { language: 'es' } });
  await settle();
  const base = await core.call('library.recording', { id: 113 });
  const seen = new Set();
  for (const [name, change] of PLAIN) {
    const { host } = await openRow(113, { recording: { ...base, speakers: [], speakers_reason: null, ...change } });
    const line = text(host.querySelector('.speaker-state'));
    assert.ok(Object.values(es).includes(line) && !Object.values(en).includes(line), `${name}: ${line}`);
    seen.add(line);
  }
  assert.equal(seen.size, 6, 'six different lines: pending and running share one, and the two expired cases');
});

test('a part whose audio could not be kept (AUD-2) adds no words to the row: the reader\'s own line says it', async () => {
  const { openRow, core } = await startSpeakers({ home: false });
  const base = await core.call('library.recording', { id: 113 });
  for (const status of ['failed', null]) {
    const { host } = await openRow(113, { recording: { ...base, speakers: [], speakers_status: status, speakers_reason: 'not_kept' } });
    assert.equal(text(host), '', String(status));
    assert.equal(host.querySelectorAll('.speaker-chip, .speaker-state button').length, 0, String(status));
  }
});
