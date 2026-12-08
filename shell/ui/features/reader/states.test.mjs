import test from 'node:test';
import assert from 'node:assert/strict';
import { openReader } from './test-kit.mjs';
import { createFakeCore } from '../../testing/fake-core.js';

const states = reader => [...reader.querySelectorAll('.reader-state')].map(node => `${node.dataset.state}: ${node.textContent}`);

// One recording's answer with some fields changed: a state the synthetic library does not hold.
async function changed(id, change) {
  const view = await createFakeCore({ schedule: fn => fn() }).call('library.recording', { id });
  return { handlers: { 'library.recording': () => change(structuredClone(view)) } };
}

test('a recording that never had kept audio says plainly that it has no player (SPK-13; why it has no speakers is the speaker row\'s line)', async () => {
  const { reader } = await openReader({ hash: '#/rec/108' });
  assert.deepEqual(states(reader), ['no_audio: Audio was not kept for this recording, so it has no player.']);
});

test('a recording whose audio expired says it has no player, whether or not its speakers were found (SPK-13)', async () => {
  const labelled = await openReader({ hash: '#/rec/110' });
  assert.deepEqual(states(labelled.reader), ['expired: This recording’s audio has expired, so it has no player.']);
  const early = await openReader({ hash: '#/rec/110', core: await changed(110, v => ({ ...v, speakers: [], speakers_status: 'none', speakers_reason: 'expired' })) });
  assert.deepEqual(states(early.reader), ['expired: This recording’s audio has expired, so it has no player.']);
});

test('a recording of several parts, one of whose audio could not be kept, says so though the rest plays (L09 deferred row 28, AUD-2)', async () => {
  const core = await changed(111, v => ({ ...v, speakers: [], speakers_status: 'none', speakers_reason: 'not_kept',
    audio: { ...v.audio, files: v.audio.files.slice(0, 2) } }));
  const { reader } = await openReader({ hash: '#/rec/111', core });
  assert.deepEqual(states(reader), ['not_kept: Speakers unavailable: the audio could not be kept.']);
  const none = await openReader({ hash: '#/rec/111', core: await changed(111, v => ({ ...v, speakers: [], speakers_reason: 'not_kept', audio: { state: 'failed', player: false, files: [] } })) });
  assert.deepEqual(states(none.reader), ['not_kept: Speakers unavailable: the audio could not be kept. This recording has no player.']);
});

test('audio still being kept, a transcript that cannot be read, and a recording still being transcribed each say so', async () => {
  const pending = await openReader({ hash: '#/rec/113', core: await changed(113, v => ({ ...v, audio: { state: 'pending', player: false, files: [] } })) });
  assert.deepEqual(states(pending.reader), ['pending: The audio is still being saved; the player appears once it is ready.']);
  const unreadable = await openReader({ hash: '#/rec/112', core: await changed(112, v => ({ ...v, unreadable: true, rows: [], audio: { state: 'unreadable', player: false, files: [] }, speakers_reason: null })) });
  assert.deepEqual(states(unreadable.reader), ['unreadable: This recording’s transcript could not be read, so there is nothing to show. Its files are left as they are.']);
  const working = await openReader({ hash: '#/rec/112', core: await changed(112, v => ({ ...v, status: 'ended' })) });
  assert.deepEqual(states(working.reader), ['working: This recording is still being transcribed. Its text appears here as each part is ready.']);
});

test('a recording with kept audio and labelled speakers has no state line', async () => {
  const { reader } = await openReader({ hash: '#/rec/101' });
  assert.deepEqual(states(reader), []);
});

test('a recording in Deleted says so; one the core will not open (gone to the Trash) says it could not be opened', async () => {
  const deleted = await openReader({ hash: '#/rec/106' });
  assert.deepEqual(states(deleted.reader).filter(line => line.startsWith('deleted')), ['deleted: This recording is in Deleted. Restore it to change it.']);
  const gone = await openReader({ hash: '#/rec/999' });
  assert.deepEqual(states(gone.reader), ['missing: This recording could not be opened. It may have gone to the Trash.']);
  assert.equal(gone.reader.querySelector('.reader-title').textContent, '');
  assert.equal(gone.reader.querySelectorAll('.turn').length, 0);
  assert.equal(gone.doc.querySelectorAll('.toast').length, 0, 'the line says it; no refusal toast as well');
});

// Every element of the reader that holds a whole line saying the audio was not kept, the
// speaker row (L19's, mounted for real) included: the innermost one, so a line counts once.
const NOT_KEPT = /could not be kept|no se pudo (conservar|guardar) el audio/;
const notKeptLines = reader => [...reader.querySelectorAll('*')]
  .filter(node => NOT_KEPT.test(node.textContent) && !node.children.some(child => NOT_KEPT.test(child.textContent)))
  .map(node => node.textContent);

test('a recording whose audio was not kept says so once, in the reader\'s own line, with the speaker row open (ruling on the not_kept line)', async () => {
  // A failed speaker step (L09 marks it so) or one not decided yet: the row's plainState has a not_kept case for each.
  for (const [language, status, player] of [['en', 'failed', true], ['en', 'failed', false], ['es', 'failed', true], ['en', null, true]]) {
    const core = await changed(111, v => ({ ...v, speakers: [], speakers_status: status, speakers_reason: 'not_kept',
      audio: player ? { ...v.audio, files: v.audio.files.slice(0, 2) } : { state: 'failed', player: false, files: [] } }));
    const { reader } = await openReader({ hash: '#/rec/111', core: { ...core, settings: { language } } });
    assert.ok(reader.querySelector('.speaker-row'), 'the speakers feature\'s row is mounted');
    const lines = notKeptLines(reader);
    assert.equal(lines.length, 1, `${language}, ${status}, player ${player}: ${JSON.stringify(lines)}`);
    assert.ok(reader.querySelector('.reader-state[data-state="not_kept"]'), 'the line is the reader\'s');
    assert.equal(reader.querySelectorAll('.speaker-state button').length, 0, 'nothing to retry: the audio is not there');
  }
});
