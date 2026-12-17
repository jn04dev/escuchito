import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { createFakeCore, NOT_RUNNING, STOPPED_TEXT } from './fake-core.js';
import { PUSHES as FRONT_END_PUSHES } from '../core/events.js';

// Appendix B as the core registers it: the names in services.py's KEPT, CHANGED and MODULES.
const SERVICES = fs.readFileSync(new URL('../../../core/escuchito_core/services.py', import.meta.url), 'utf8');
const between = (from, to) => SERVICES.slice(SERVICES.indexOf(from), SERVICES.indexOf(to, SERVICES.indexOf(from)));
const names = text => [...text.matchAll(/"([a-z_]+(?:\.[a-z_]+)*)"/g)].map(m => m[1]);
const APPENDIX_B = [...names(between('KEPT = frozenset', 'CHANGED')), ...names(between('CHANGED = frozenset', '\n')), ...names(between('MODULES = (', 'NEW ='))].sort();
const CORE_PUSHES = names(between('PUSHES = frozenset', '\n\n')).sort();

function setup(options = {}) {
  const timers = [];
  const core = createFakeCore({ ...options, schedule: fn => timers.push(fn) });
  const heard = [];
  for (const name of CORE_PUSHES) core.on(name, payload => heard.push([name, payload]));
  const run = () => { while (timers.length) timers.shift()(); };
  return { core, heard, run };
}

// One call of each method with parameters it accepts, on the synthetic library.
const SAMPLES = {
  'settings.set': { values: { language: 'es' } }, command: { kind: 'add_marker' }, 'command.result': { id: 1 },
  'device.rename': { device_id: '0A1B2C3D-0000-4000-8000-00000000F00D', name: 'Mine' }, 'transcripts.review': { id: 105, action: 'delete' },
  'transcripts.batch': { ids: [101, 102], action: 'delete' }, 'library.search': { text: 'garden' }, 'library.recording': { id: 101 },
  'library.audio': { session_id: 101 }, 'library.retry_summary': { id: 102 }, 'library.retry_part': { segment_id: 1042 },
  'speakers.name': { speaker_id: 1013, name: 'Teo Ensayo' }, 'speakers.unname': { speaker_id: 1011 }, 'speakers.merge': { speaker_id: 1022, into_speaker_id: 1021 },
  'speakers.undo': { session_id: 101 },
  'speakers.suggestion': { session_id: 101 }, 'speakers.auto': { speaker_id: 1122, answer: 'keep' }, 'speakers.dismiss': { speaker_id: 1023 }, 'speakers.retry': { session_id: 103 },
  'people.rename': { person_id: 3, name: 'Mara M.' }, 'people.delete': { person_id: 2 }, 'people.delete_voiceprints': { confirm: true },
  'export.write': { ids: [101], format: 'text' }, 'models.download': { id: '3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced' },
  'models.cancel': { id: 'parakeet-ultra-Q8_0' },
  'usb.resolve_volume': { path: '/Volumes/IC_RECORDER/REC_FILE' },
  'usb.eject': { volume_uuid: 'FAKE-UUID-IC-RECORDER' },
  'device.pendants.switch': { device_id: '0A1B2C3D-0000-4000-8000-00000000F00D' },
  'device.pendants.forget': { device_id: '0A1B2C3D-0000-4000-8000-00000000F00D' },
  'device.claim.confirm': { confirm: true },
  'updater.check': { user_initiated: true },
  'updater.install': null,
};

test('the fake core serves exactly the methods of appendix B, as services.py lists them', () => {
  assert.equal(APPENDIX_B.length, 61);
  assert.deepEqual(setup().core.methods(), APPENDIX_B);
});

test('every method answers from the synthetic data (shutdown last: it stops the core)', async () => {
  const { core, run } = setup({ settings: { usb_recorders: [{ volume_uuid: 'FAKE-UUID-IC-RECORDER', label: 'IC_RECORDER', subpath: 'REC_FILE', enabled: true }] } });
  // A turn of recording 111 as the data holds it: its first line, moved to another speaker.
  const line = core.data.recordings.find(r => r.id === 111).lines[0];
  SAMPLES['speakers.move_turn'] = { to_speaker_id: line.speaker_id === 1112 ? 1111 : 1112, session_id: 111, speaker_id: line.speaker_id, start_s: line.start_s, end_s: line.end_s };
  for (const method of APPENDIX_B.filter(name => name !== 'shutdown' && name !== 'updater.install')) {
    const answer = await core.call(method, SAMPLES[method] ?? null).catch(error => assert.fail(`${method}: ${error.message}`));
    assert.equal(typeof answer, 'object', method);
    run();
  }
  await assert.rejects(core.call('updater.install'), { message: /No verified update is available/ });
  assert.deepEqual(await core.call('shutdown'), { ok: true });
  run();
  assert.equal(core.isStopped(), true);
});

test('every push of appendix B is sent, and the list is the front end\'s', async () => {
  assert.deepEqual(CORE_PUSHES, [...FRONT_END_PUSHES].sort());
  const { core, heard, run } = setup();
  await core.call('settings.set', { values: { appearance: 'dark' } });
  await core.call('command', { kind: 'add_marker' });
  await core.call('device.claim');
  await core.call('transcripts.review', { id: 105, action: 'delete' });
  await core.call('export.write', { ids: [101, 106], format: 'markdown' });
  run();
  assert.deepEqual([...new Set(heard.map(([name]) => name))].sort(), CORE_PUSHES);
  const claim = heard.filter(([name]) => name === 'claim_progress').map(([, payload]) => payload.phase);
  assert.deepEqual(claim, ['scanning', 'failed']);
  const exported = heard.filter(([name]) => name === 'job_progress').map(([, payload]) => payload);
  assert.deepEqual(exported.map(job => job.state), ['running', 'running', 'done']);
  assert.deepEqual(exported[2].result.failed, [{ id: 106, code: 'deleted', error: 'the recording is in Deleted' }]);
});

test('a refusal has the server\'s shape: code -32603, "<Kind>: <why>"; an unknown method -32601', async () => {
  const { core } = setup();
  await assert.rejects(core.call('library.recording', { id: 999 }), { code: -32603, message: 'LibraryError: recording 999 not found' });
  await assert.rejects(core.call('settings.set', { values: { language: 'fr' } }), { code: -32603, message: /^ValueError: language must be/ });
  await assert.rejects(core.call('jev.connect'), { code: -32601, message: "no such method: 'jev.connect'" });
});

test('W33\'s forcing step: claiming a pendant while recording is refused with the core\'s words', async () => {
  const { core } = setup({ state: ['recording'] });
  await assert.rejects(core.call('device.claim'), { message: 'AppError: stop capture before claiming a device' });
});

test('no model installed and a failed load show in health\'s model check (MOD-6, deferred row 17)', async () => {
  const model = async state => (await setup({ state }).core.call('health')).checks.find(check => check.id === 'model');
  assert.equal((await model([])).status, 'ok');
  assert.equal((await model(['no-model'])).status, 'warning');
  const failed = await model(['model-failed']);
  assert.equal(failed.status, 'error');
  // L33's words (models/store.py health_check, :343-348): the file, where it was found, the error.
  assert.match(failed.detail, /^\/fake-core\/models\/\S+\.gguf \(app\) failed to load \([A-Za-z]+: [^)]+\); recordings wait until it loads: it is tried again every 10 minutes, at once when the file changes, and when the worker restarts$/);
});

test('a download of the speech model clears "no model" when it is done', async () => {
  const { core, run } = setup({ state: ['no-model'] });
  const speech = async () => (await core.call('models.list')).models.find(m => m.kind === 'speech');
  assert.equal((await speech()).installed, false);
  await core.call('models.download', { id: 'parakeet-ultra-Q8_0' });
  run();
  assert.equal((await speech()).installed, true);
  assert.equal((await core.call('health')).checks.find(check => check.id === 'model').status, 'ok');
});

test('a Download straight after Cancel starts a new job, and the cancelled job\'s end leaves it current (L33)', async () => {
  // models/service.py: Cancel drops the job from the model's current download at once, and a
  // job's end removes the entry only while it still names that job.
  const timers = [];
  const core = createFakeCore({ state: ['no-model'], schedule: fn => timers.push(fn) });
  const ends = [];
  core.on('job_progress', job => { if (job.state !== 'running') ends.push([job.job_id, job.state]); });
  const speech = { id: 'parakeet-ultra-Q8_0' };
  const listed = async () => (await core.call('models.list')).models.find(m => m.id === speech.id);
  const replies = [await core.call('models.download', speech), await core.call('models.cancel', speech)];
  const afterCancel = (await listed()).job_id;
  replies.push(await core.call('models.cancel', speech), await core.call('models.download', speech));
  assert.deepEqual({ replies, afterCancel }, { replies: [{ job_id: 1 }, { cancelled: true }, { cancelled: false }, { job_id: 2 }], afterCancel: null });
  timers.shift()();   // the cancelled job 1 runs to its end; job 2 waits
  assert.equal((await listed()).job_id, 2, 'job 1\'s end leaves job 2 the model\'s download');
  while (timers.length) timers.shift()();
  assert.deepEqual(ends, [[1, 'cancelled'], [2, 'done']]);
  assert.equal((await listed()).installed, true, 'job 2 installed the model');
});

test('transcription stopped shows in status, and the restart action clears it with a status push', async () => {
  const { core, heard, run } = setup();
  core.force('transcription-stopped');
  run();
  assert.equal(heard.at(-1)[1].transcription_stopped, true);
  assert.deepEqual(await core.call('processes.restart_worker'), { started: true });
  run();
  assert.equal(heard.at(-1)[1].transcription_stopped, false);
  assert.equal((await core.call('status')).processes.worker, true);
});

test('low disk space shows in storage.usage against the floor setting (AUD-8)', async () => {
  assert.equal((await setup().core.call('storage.usage')).disk.low, false);
  const low = await setup({ state: ['low-disk'] }).core.call('storage.usage');
  assert.deepEqual([low.disk.low, low.disk.floor_gb], [true, 5]);
});

test('a stopped core tells its listeners in the shell\'s words and answers nothing more (W12)', async () => {
  const { core } = setup();
  const told = [];
  core.onCoreError(text => told.push(text));
  core.force('core-stopped');
  assert.deepEqual(told, [STOPPED_TEXT]);
  await assert.rejects(core.call('status'), { message: NOT_RUNNING, stopped: true });
});

test('settings, an empty library and a lane\'s own handler are the caller\'s to choose', async () => {
  const core = createFakeCore({ settings: { language: 'es', appearance: 'dark' }, empty: true, handlers: { 'library.search': () => ({ mine: true }) } });
  const status = await core.call('status');
  assert.deepEqual([status.settings.language, status.settings.appearance], ['es', 'dark']);
  assert.deepEqual((await core.call('library.days')).days, []);
  assert.deepEqual(await core.call('library.search', { text: 'x' }), { mine: true });
  assert.throws(() => createFakeCore({ state: ['on-fire'] }), /unknown fake core state/);
});

test('a list item and a recording carry the keys the core\'s read model gives (library/query.py)', async () => {
  const { core } = setup();
  const day = (await core.call('library.days', { limit: 1 })).days[0];
  assert.deepEqual(Object.keys(day).sort(), ['day', 'parts', 'totals']);
  assert.deepEqual(Object.keys(day.parts), ['morning', 'afternoon', 'evening', 'night']);
  const item = Object.values(day.parts).flat()[0];
  assert.deepEqual(Object.keys(item).sort(), ['audio_kept', 'clock', 'day', 'deleted', 'duration_s', 'id', 'imported_at', 'no_speech', 'part', 'partial',
    'recorded_at', 'recorded_time_source', 'source', 'speakers', 'status', 'title', 'title_source', 'unreadable']);
  const one = await core.call('library.recording', { id: 104 });
  assert.deepEqual(Object.keys(one).sort(), ['audio', 'clock', 'day', 'deleted', 'duration_s', 'id', 'imported_at', 'kind', 'language', 'part', 'partial',
    'recorded_at', 'recorded_time_source', 'rows', 'speakers', 'speakers_reason', 'speakers_status', 'status', 'summary', 'title', 'title_source', 'transcript_path', 'unreadable']);
  assert.deepEqual(one.rows.map(row => row.type).filter((type, at, all) => all.indexOf(type) === at), ['line', 'failed']);
  assert.deepEqual(Object.keys(one.rows[0]).sort(), ['end_s', 'pieces', 'segment_id', 'speaker', 'start_s', 'text', 'type']);
});

test('the 01:30 recording sits on the day before, under Night (LIB-5)', async () => {
  const { core } = setup();
  const one = await core.call('library.recording', { id: 115 });
  assert.equal(one.recorded_at.slice(0, 10), '2026-11-11');
  assert.deepEqual([one.day, one.part, one.clock], ['2026-11-10', 'night', '01:30']);
});

test('a recording with a failed part is partial in the list and the reader, and a plain one is not (publish.py:674-677)', async () => {
  const { core } = setup();
  const listed = (await core.call('library.days')).days.flatMap(day => Object.values(day.parts).flat());
  const read = async id => (await core.call('library.recording', { id })).partial;
  assert.deepEqual({ list: [101, 104].map(id => listed.find(one => one.id === id).partial), reader: [await read(101), await read(104)] },
    { list: [false, true], reader: [false, true] });
});

test('an import is placed and ordered by its import time, as the core orders by the same time (days.py stamp_of, query.py _STAMP)', async () => {
  const { core } = setup();
  // A recording made at 18:40 on the day of import 107 (started 18:10, imported 19:05): the
  // core orders a day's recordings by import time for an import, so it comes before 107.
  // Two more that night, at 23:00 and at 01:30 the next morning: the night part holds both,
  // ordered by time, so 23:00 comes first though its clock reads later.
  const made = (id, at) => ({ ...structuredClone(core.data.recordings.find(r => r.id === 106)), id, deleted: false, started_at: at });
  core.data.recordings.push(made(198, '2026-11-16T18:40:00'), made(197, '2026-11-17T01:30:00'), made(196, '2026-11-16T23:00:00'));
  const listed = (await core.call('library.days', { before: '2026-11-17', limit: 1 })).days[0];
  assert.deepEqual(Object.values(listed.parts).flat().map(one => [one.id, one.clock]), [[198, '18:40'], [107, '19:05'], [196, '23:00'], [197, '01:30']]);
});

test('search finds words (accents ignored), a person, and a date, with the chips it understood', async () => {
  const { core } = setup();
  // A word with an accent, from the data, typed without it.
  const accented = core.data.recordings.flatMap(r => r.lines).map(l => l.text.split(' ').find(w => /[áéíóú]/.test(w))).find(Boolean);
  const typed = accented.normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace(/[^a-z]/gi, '');
  const words = await core.call('library.search', { text: typed });
  assert.ok(words.total.passages > 0, typed);
  assert.deepEqual(words.understood.map(part => part.kind), ['words']);
  const person = await core.call('library.search', { text: 'Ana Prueba today' });
  assert.deepEqual(person.understood.map(part => [part.kind, part.text]), [['person', 'Ana Prueba'], ['date', 'today']]);
  assert.ok(person.days.every(day => day.day === '2026-11-20'));
});

test('a word typed with capitals, an accent and a comma finds what the plain word finds', async () => {
  const { core } = setup();
  const search = async text => (await core.call('library.search', { text })).total;
  const plain = await search('lentil');
  assert.ok(plain.passages > 0, 'the synthetic lines say lentil');
  assert.deepEqual(await search('Léntil,'), plain);
});

test('the settings carry the keys of spec appendix A, the speaker threshold included (0.7 to 1.1)', async () => {
  const { core } = setup();
  assert.equal((await core.call('settings.get')).speaker_threshold, 0.8);
  assert.equal((await core.call('settings.set', { values: { speaker_threshold: 1.0 } })).speaker_threshold, 1.0);
  await assert.rejects(core.call('settings.set', { values: { speaker_threshold: 1.5 } }), { message: /^ValueError: speaker_threshold/ });
  await assert.rejects(core.call('settings.set', { values: { retain_audio: true } }), { message: 'ValueError: unknown setting(s): retain_audio' });
});

test('"Delete all saved voices" empties every person\'s voiceprints: the listing and a library_changed show it', async () => {
  const { core, heard, run } = setup();
  const counts = async () => (await core.call('people.list')).people.map(p => p.voiceprints);
  assert.ok((await counts()).some(count => count > 0));
  run();
  heard.length = 0;
  const saved = (await counts()).reduce((sum, count) => sum + count, 0);
  assert.deepEqual(await core.call('people.delete_voiceprints', { confirm: true }), { voiceprints: saved });
  run();
  assert.ok(heard.some(([name]) => name === 'library_changed'));
  assert.ok((await counts()).every(count => count === 0));
  assert.deepEqual(await core.call('people.delete_voiceprints', { confirm: true }), { voiceprints: 0 });
});

test('a person deleted takes their voiceprints with them', async () => {
  const { core } = setup();
  const before = (await core.call('people.list')).people.find(p => p.voiceprints > 0);
  assert.equal((await core.call('people.delete', { person_id: before.id })).voiceprints, before.voiceprints);
  const left = (await core.call('people.list')).people.reduce((n, p) => n + p.voiceprints, 0);
  assert.deepEqual(await core.call('people.delete_voiceprints', { confirm: true }), { voiceprints: left });
});

test('settings refused while recording are refused while paused or transcribing too, and allowed when idle', async () => {
  for (const state of ['recording', 'paused', 'transcribing']) {
    const { core } = setup({ state: [state] });
    assert.equal((await core.call('status')).state, state);
    await assert.rejects(core.call('settings.set', { values: { source: 'omi' } }), /unavailable while capture or transcription is active/, state);
    assert.equal((await core.call('settings.set', { values: { appearance: 'dark', watch_folders: [] } })).appearance, 'dark', state);
  }
  assert.equal((await setup().core.call('settings.set', { values: { source: 'omi' } })).source, 'omi');
});
