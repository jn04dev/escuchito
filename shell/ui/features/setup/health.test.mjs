// Health Check (UI-12, #/health), carried from 0.2.10, with the model checked against the
// catalogue (W18 as 1.0.0 changes it). Rows W17 to W21 of the warning table (plan Appendix A).
import test from 'node:test';
import assert from 'node:assert/strict';
import { startInFakeWindow } from '../../testing/shell-window.js';
import * as setup from './setup.js';

const open = (core = {}, more = {}) => startInFakeWindow({ core, hash: '#/health', overrides: { setup }, ...more });
const rows = doc => [...doc.querySelectorAll('[data-slot="page"] [data-check]')].map(row => ({
  id: row.dataset.check, name: row.querySelector('.health-name').textContent, status: row.querySelector('.health-status').textContent,
}));
const row = (doc, id) => doc.querySelector(`[data-slot="page"] [data-check="${id}"]`);
// The core's checks (app_service.py `_health`) with some changed, in its order.
function checks(changed = {}) {
  const base = [['disk', 'ok', '182000000000 bytes free'], ['permissions', 'ok', '/fake-core/home'], ['dependency:sqlite3', 'ok', 'available'],
    ['dependency:sounddevice', 'ok', 'available'], ['audio-decoder', 'ok', '/fake-core/bin/ffmpeg'], ['model', 'ok', '/fake-core/models/m.gguf (app)'],
    ['supervisor', 'ok', 'running'], ['worker', 'ok', 'running'], ['consent', 'ok', 'consent accepted']];
  return { checks: base.map(([id, status, detail]) => ({ id, status, detail, ...changed[id] })) };
}

test('Health Check lists every check of the core, in its order, by its plain name, each Ready', async () => {
  const { doc, root } = await open();
  assert.equal(root.dataset.route, 'health');
  assert.equal(doc.querySelector('[data-slot="page"] h1').textContent, 'Health Check');
  assert.deepEqual(rows(doc), [
    { id: 'disk', name: 'Free storage', status: 'Ready' },
    { id: 'permissions', name: 'Saving recordings', status: 'Ready' },
    { id: 'dependency:sqlite3', name: 'Conversation library', status: 'Ready' },
    { id: 'dependency:sounddevice', name: 'Microphone support', status: 'Ready' },
    { id: 'audio-decoder', name: 'Reading audio files', status: 'Ready' },
    { id: 'model', name: 'Speech model', status: 'Ready' },
    { id: 'supervisor', name: 'Recording service', status: 'Ready' },
    { id: 'worker', name: 'Transcription processing', status: 'Ready' },
    { id: 'consent', name: 'Recording consent', status: 'Ready' },
  ]);
  const details = row(doc, 'disk').querySelector('details');
  assert.equal(details.querySelector('summary').textContent, 'Details');
  assert.match(details.textContent, /disk/);
  assert.match(details.textContent, /bytes free/);
});

test('W17: free space at or under 1 GB reads Needs attention', async () => {
  const { doc } = await open({ handlers: { health: () => checks({ disk: { status: 'warning', detail: '900000000 bytes free' } }) } });
  assert.equal(rows(doc)[0].status, 'Needs attention');
  assert.match(row(doc, 'disk').querySelector('.health-detail').textContent, /900000000 bytes free/);
});

test('W18: no speech model reads Needs attention and offers the download, which opens the model\'s settings (MOD-6)', async () => {
  const { doc, env, settle } = await open({ state: ['no-model'] });
  const model = row(doc, 'model');
  assert.equal(model.querySelector('.health-status').textContent, 'Needs attention');
  assert.match(model.querySelector('.health-detail').textContent, /not installed/);
  model.querySelector('[data-action="download-model"]').click();
  await settle();
  assert.equal(env.location.hash, '#/settings/transcription');
});

test('W18, deferred row 17: a model that failed to load reads Unavailable, with the core\'s words for why', async () => {
  const { doc } = await open({ state: ['model-failed'] });
  const model = row(doc, 'model');
  assert.equal(model.querySelector('.health-status').textContent, 'Unavailable');
  assert.match(model.querySelector('.health-detail').textContent, /failed to load/);
  assert.ok(model.querySelector('[data-action="download-model"]'));
  assert.equal(!!row(doc, 'disk').querySelector('[data-action="download-model"]'), false, 'only the model row offers it');
});

test('W19: consent not accepted reads Needs attention', async () => {
  const { doc } = await open({ handlers: { health: () => checks({ consent: { status: 'warning', detail: 'onboarding consent required' } }) } });
  assert.deepEqual(rows(doc).at(-1), { id: 'consent', name: 'Recording consent', status: 'Needs attention' });
});

test('W20: a home Escuchito cannot write to reads Unavailable', async () => {
  const { doc } = await open({ handlers: { health: () => checks({ permissions: { status: 'error' } }) } });
  assert.deepEqual(rows(doc)[1], { id: 'permissions', name: 'Saving recordings', status: 'Unavailable' });
});

// W21 cannot be forced on the packaged app (the bundle would have to change): this is the
// named fake-core test the plan asks for (Appendix A, W21; T0-2).
test('W21 (fake core): a missing bundled part, a dependency:* check reported as error, reads Unavailable', async () => {
  const { doc } = await open({ handlers: { health: () => checks({
    'dependency:sqlite3': { status: 'error', detail: 'not installed' },
    'dependency:sounddevice': { status: 'error', detail: 'ModuleNotFoundError: No module named \'sounddevice\'' },
    'audio-decoder': { status: 'error', detail: 'ffmpeg not found' },
  }) } });
  assert.deepEqual(rows(doc).slice(2, 5), [
    { id: 'dependency:sqlite3', name: 'Conversation library', status: 'Unavailable' },
    { id: 'dependency:sounddevice', name: 'Microphone support', status: 'Unavailable' },
    { id: 'audio-decoder', name: 'Reading audio files', status: 'Unavailable' },
  ]);
  assert.match(row(doc, 'audio-decoder').querySelector('.health-detail').textContent, /ffmpeg not found/);
});

test('a check the page does not know is shown as a background service, with its id in Details', async () => {
  const { doc } = await open({ handlers: { health: () => ({ checks: [{ id: 'summary', status: 'error', detail: 'exited (1)' }] }) } });
  assert.deepEqual(rows(doc), [{ id: 'summary', name: 'Background service', status: 'Unavailable' }]);
  assert.match(row(doc, 'summary').querySelector('details').textContent, /summary/);
});

test('Check again asks the core again and shows what it says now', async () => {
  let disk = 'ok';
  const { doc, settle } = await open({ handlers: { health: () => checks({ disk: { status: disk } }) } });
  assert.equal(rows(doc)[0].status, 'Ready');
  disk = 'warning';
  doc.querySelector('[data-slot="page"] [data-action="check-again"]').click();
  await settle();
  assert.equal(rows(doc)[0].status, 'Needs attention');
});

test('when the core cannot answer, the page says Health Check is unavailable', async () => {
  const { doc } = await open({ handlers: { health: () => { throw new Error('the checks could not run'); } } });
  assert.equal(rows(doc).length, 0);
  assert.equal(doc.querySelector('[data-slot="page"] [data-health-problem]').textContent, 'Health Check unavailable.');
});

test('Health Check speaks Spanish when the core\'s language is Spanish, and Back goes home', async () => {
  const { doc, env, settle } = await open({ settings: { language: 'es' }, state: ['no-model'] });
  assert.equal(doc.querySelector('[data-slot="page"] h1').textContent, 'Salud');
  assert.deepEqual([rows(doc)[0].status, rows(doc)[5].status, rows(doc)[5].name], ['Listo', 'Requiere atención', 'Modelo de voz']);
  const back = doc.querySelector('[data-slot="page"] [data-action="back"]');
  assert.equal(back.getAttribute('aria-label'), 'Atrás');
  back.click();
  await settle();
  assert.equal(env.location.hash, '#/');
});

test('a row that is not Ready shows the core\'s words once: under its name, with only the id left in Details', async () => {
  const { doc } = await open({ state: ['model-failed'] });
  const model = row(doc, 'model');
  assert.equal(model.textContent.split('failed to load').length - 1, 1);
  assert.match(model.querySelector('details').textContent, /model/);
  assert.match(row(doc, 'disk').querySelector('details').textContent, /bytes free/, 'a Ready row keeps its words in Details');
});
