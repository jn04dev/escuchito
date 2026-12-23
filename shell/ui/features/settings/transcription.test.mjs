// Transcription (MOD-4, MOD-6, PKG-3, SAT-7 and SAT-30 as Settings shows them): every catalogue
// model installed or not and where it was found, a download that starts only from the user
// and shows the model's licence notice first, its progress, Cancel, a file the core refused
// with its reason, and the model step first-run setup embeds.
import test from 'node:test';
import assert from 'node:assert/strict';
import * as settings from './settings.js';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { createFakeCore } from '../../testing/fake-core.js';
import fs from 'node:fs';
import { fileURLToPath } from 'node:url';

const words = node => node?.textContent.replace(/\s+/g, ' ').trim() ?? null;
const SPEECH = 'parakeet-ultra-Q8_0';
const VOICES = '3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced';
const row = (doc, id) => doc.querySelector(`[data-model="${id}"]`);
const press = (doc, id, action) => row(doc, id).querySelector(`[data-action="${action}"]`).click();
const sheet = doc => doc.querySelector('.sheet');

// A fake core whose jobs wait to be run, and whose other work (replies' pushes) runs in
// `settle`: so a download can be watched half way, and cancelled before it ends.
function heldCore(options = {}) {
  const work = [];
  const jobs = [];
  const core = createFakeCore({ ...options, schedule: (fn, _ms, jobId) => (jobId ? jobs : work).push(fn) });
  const settle = async () => { for (let round = 0; round < 12; round += 1) { while (work.length) work.shift()(); await new Promise(done => setImmediate(done)); } };
  // Run the held job's work; its pushes then arrive one `step` at a time.
  const runJob = () => jobs.shift()();
  const step = () => work.shift()();
  return { core, settle, runJob, step, jobs, work };
}

async function openHeld(options = {}, hash = '#/settings/transcription') {
  const held = heldCore(options);
  const window = await startInFakeWindow({ hash, overrides: { settings }, fakeCore: held.core });
  await held.settle();
  return { ...window, ...held };
}

test('every catalogue model shows, installed or not, with where it was found, its size and licence (MOD-4)', async () => {
  const { doc } = await startInFakeWindow({ hash: '#/settings/transcription', overrides: { settings } });
  assert.deepEqual([...doc.querySelectorAll('[data-model]')].map(node => node.dataset.model), [SPEECH, 'Nemotron-3-Diarization-Q8_0', 'sherpa-onnx-pyannote-segmentation-3-0', VOICES]);
  assert.match(words(row(doc, SPEECH)), /Parakeet Ultra \(Q8_0\)/);
  assert.match(words(row(doc, SPEECH)), /Speech model/);
  assert.match(words(row(doc, SPEECH)), /Installed in Escuchito's models folder/);
  assert.match(words(row(doc, SPEECH)), /740 MB/);
  assert.match(words(row(doc, SPEECH)), /CC-BY-4.0/);
  assert.equal(row(doc, SPEECH).querySelector('[data-action="model-download"]') === null, true);
  assert.match(words(row(doc, VOICES)), /Not installed/);
  assert.match(words(row(doc, VOICES)), /28 MB/);
  assert.ok(row(doc, VOICES).querySelector('[data-action="model-download"]'));
  assert.match(words(doc.querySelector('.models-folder')), /\/fake-core\/models/);
  // No picker: one speech model (C6).
  assert.equal(doc.querySelector('.settings-section select') === null, true);
});

test('Nemotron 3 is the one marked Recommended, and says what the backup does until it is installed', async () => {
  const LABELS = 'Nemotron-3-Diarization-Q8_0';
  const { doc, core, settle } = await openHeld();
  assert.deepEqual([...doc.querySelectorAll('.model-recommended')].map(words), ['Recommended']);
  assert.equal(words(row(doc, LABELS).querySelector('.model-recommended')), 'Recommended');
  assert.match(words(row(doc, LABELS)), /Not installed\. Until it is, the backup model labels who spoke, less accurately\./);
  assert.ok(row(doc, LABELS).querySelector('[data-action="model-download"]'));
  press(doc, LABELS, 'model-download');
  await settle();
  assert.match(words(sheet(doc)), /Nemotron 3 Diarization/);
  assert.equal((await core.call('models.list')).models[1].installed, false);   // the sheet's Download starts it
});

test('with no backup installed either, the recommended model says only that it is not installed', async () => {
  const none = inner => ({ ...inner, call: async (method, params) => {
    const answer = await inner.call(method, params);
    if (method === 'models.list') answer.models = answer.models.map(m => ({ ...m, installed: false }));
    return answer;
  } });
  const { doc } = await startInFakeWindow({ hash: '#/settings/transcription', overrides: { settings }, wrap: none });
  assert.doesNotMatch(words(row(doc, 'Nemotron-3-Diarization-Q8_0')), /backup/);
  assert.match(words(row(doc, 'Nemotron-3-Diarization-Q8_0')), /Recommended.*Not installed/);
});

test('a model found in the shared cache says so, read only (MOD-3)', async () => {
  const shared = inner => ({ ...inner, call: async (method, params) => {
    const answer = await inner.call(method, params);
    if (method === 'models.list') answer.models[0] = { ...answer.models[0], where: 'shared cache', path: '/fake-core/hf/models--handy-computer--parakeet-ultra-gguf/snapshots/a1539be/parakeet-ultra-Q8_0.gguf' };
    return answer;
  } });
  const { doc } = await startInFakeWindow({ hash: '#/settings/transcription', overrides: { settings }, wrap: shared });
  assert.match(words(row(doc, SPEECH)), /Found in the shared Hugging Face cache, used read only/);
  assert.match(words(row(doc, SPEECH)), /models--handy-computer--parakeet-ultra-gguf/);
});

test('Download shows the model\'s licence notice first and starts nothing until confirmed (PKG-3, MOD-5)', async () => {
  const { doc, core, jobs, settle } = await openHeld();
  press(doc, VOICES, 'model-download');
  await settle();
  assert.ok(sheet(doc), 'the notice opens in a sheet');
  assert.match(words(sheet(doc)), /3D-Speaker CAM\+\+: licence Apache-2\.0\./);
  assert.match(words(sheet(doc)), /28 MB/);
  assert.match(words(sheet(doc)), /\/fake-core\/models/);
  assert.equal(jobs.length, 0, 'nothing downloads before the confirm');
  sheet(doc).querySelector('[data-action="cancel"]').click();
  await settle();
  assert.equal(sheet(doc) === null, true);
  assert.equal(jobs.length, 0);
  assert.equal((await core.call('models.list')).models[2].job_id, null);
});

test('the download sheet shows the licence text the Licences screen ships, under the notice (PKG-3, SAT-30)', async t => {
  // The page's fetch, answered from the shipped files, as the app's own origin answers it.
  const fetched = [];
  const original = globalThis.fetch;
  globalThis.fetch = async url => {
    fetched.push(String(url).replace(/^.*third_party\/licences\//, ''));
    try {
      return { ok: true, status: 200, text: async () => fs.readFileSync(fileURLToPath(url), 'utf8') };
    } catch {
      return { ok: false, status: 404, text: async () => '' };
    }
  };
  t.after(() => { globalThis.fetch = original; });
  const { doc, settle, jobs } = await openHeld();
  press(doc, VOICES, 'model-download');
  await settle();
  const text = words(sheet(doc));
  assert.match(text, /Apache License/);
  assert.match(text, /Version 2\.0, January 2004/);
  assert.ok(text.indexOf('3D-Speaker CAM++: licence Apache-2.0.') < text.indexOf('Apache License'), 'the text comes under the notice');
  assert.deepEqual(fetched, ['index.json', '3dspeaker-campplus/NOTICE.txt', '3dspeaker-campplus/LICENSE']);
  assert.equal(jobs.length, 0, 'reading the text starts nothing');
});

test('a licence text that cannot be read leaves the notice, and says where the text is', async () => {
  const { doc, settle } = await openHeld();
  const original = globalThis.fetch;
  globalThis.fetch = async () => { throw new TypeError('Failed to fetch'); };
  try {
    press(doc, VOICES, 'model-download');
    await settle();
  } finally {
    globalThis.fetch = original;
  }
  assert.match(words(sheet(doc)), /3D-Speaker CAM\+\+: licence Apache-2\.0\./);
  assert.match(words(sheet(doc)), /Settings, Licences/);
  assert.doesNotMatch(words(sheet(doc)), /Failed to fetch/);
  assert.ok(sheet(doc).querySelector('[data-action="download"]'));
});

test('a confirmed download shows its progress and ends installed, with a toast (MOD-4)', async () => {
  const { doc, core, settle, runJob, step, work } = await openHeld();
  press(doc, VOICES, 'model-download');
  await settle();
  sheet(doc).querySelector('[data-action="download"]').click();
  await settle();
  assert.match(words(row(doc, VOICES)), /Downloading/);
  assert.ok(row(doc, VOICES).querySelector('[data-action="model-cancel"]'));
  runJob();
  step();   // half way
  assert.match(words(row(doc, VOICES)), /50%/);
  assert.match(words(row(doc, VOICES)), /14 MB of 28 MB/);
  assert.equal(row(doc, VOICES).querySelector('progress').getAttribute('value'), '14000000');
  while (work.length) step();
  await settle();
  assert.match(words(row(doc, VOICES)), /Installed in Escuchito's models folder/);
  assert.equal(row(doc, VOICES).querySelector('progress') === null, true);
  assert.ok([...doc.querySelectorAll('.toast')].some(toast => /3D-Speaker CAM\+\+ is downloaded/.test(words(toast))));
  assert.equal((await core.call('models.list')).models[2].installed, true);
});

test('a download already running when the page opens shows its progress (MOD-4)', async () => {
  const held = heldCore({ state: ['no-model'] });
  await held.core.call('models.download', { id: SPEECH });
  const { doc } = await startInFakeWindow({ hash: '#/settings/transcription', overrides: { settings }, fakeCore: held.core });
  await held.settle();
  assert.match(words(row(doc, SPEECH)), /Downloading/);
  held.runJob();
  held.step();
  assert.match(words(row(doc, SPEECH)), /50%/);
});

test('Cancel stops the download, and the model is offered again (MOD-4)', async () => {
  const { doc, core, settle, runJob } = await openHeld({ state: ['no-model'] });
  press(doc, SPEECH, 'model-download');
  await settle();
  sheet(doc).querySelector('[data-action="download"]').click();
  await settle();
  press(doc, SPEECH, 'model-cancel');
  await settle();
  runJob();
  await settle();
  assert.match(words(row(doc, SPEECH)), /Not installed/);
  assert.ok(row(doc, SPEECH).querySelector('[data-action="model-download"]'));
  assert.equal((await core.call('models.list')).models[0].installed, false);
});

test('a download the core can no longer cancel says it is being put in place', async () => {
  const late = inner => ({ ...inner, call: (method, params) => (method === 'models.cancel' ? Promise.resolve({ cancelled: false }) : inner.call(method, params)) });
  const held = heldCore({ state: ['no-model'] });
  const { doc } = await startInFakeWindow({ hash: '#/settings/transcription', overrides: { settings }, fakeCore: held.core, wrap: late });
  await held.settle();
  press(doc, SPEECH, 'model-download');
  await held.settle();
  sheet(doc).querySelector('[data-action="download"]').click();
  await held.settle();
  press(doc, SPEECH, 'model-cancel');
  await held.settle();
  assert.match(words(row(doc, SPEECH)), /can no longer be cancelled/);
});

test('a download that fails says why and offers the download again', async () => {
  const pushes = new Set();
  const failing = inner => ({
    ...inner,
    on: (name, fn) => { if (name === 'job_progress') pushes.add(fn); return inner.on(name, fn); },
    call: (method, params) => (method === 'models.download' ? Promise.resolve({ job_id: 77 }) : inner.call(method, params)),
  });
  const { doc, settle } = await startInFakeWindow({ hash: '#/settings/transcription', overrides: { settings }, core: { state: ['no-model'] }, wrap: failing });
  press(doc, SPEECH, 'model-download');
  await settle();
  sheet(doc).querySelector('[data-action="download"]').click();
  await settle();
  for (const fn of pushes) fn({ job_id: 77, kind: 'models.download', state: 'failed', error: 'huggingface.co refused the download (HTTP 403)' });
  await settle();
  assert.match(words(row(doc, SPEECH)), /Download failed: huggingface.co refused the download \(HTTP 403\)/);
  assert.ok(row(doc, SPEECH).querySelector('[data-action="model-download"]'));
});

// A core whose `models.download` answers `{ job_id: 77 }` only on `answer()`, and whose
// `job_progress` pushes the test sends itself with `push(...)`: so a job can end before the
// answer to the call that started it.
async function openWithHeldDownload() {
  const pushes = new Set();
  const answers = [];
  const held = inner => ({
    ...inner,
    on: (name, fn) => { if (name === 'job_progress') pushes.add(fn); return inner.on(name, fn); },
    call: (method, params) => (method === 'models.download' ? new Promise(done => answers.push(() => done({ job_id: 77 }))) : inner.call(method, params)),
  });
  const window = await startInFakeWindow({ hash: '#/settings/transcription', overrides: { settings }, wrap: held });
  press(window.doc, VOICES, 'model-download');
  await window.settle();
  sheet(window.doc).querySelector('[data-action="download"]').click();
  await window.settle();
  const push = message => { for (const fn of pushes) fn({ job_id: 77, kind: 'models.download', ...message }); };
  const answer = () => { while (answers.length) answers.shift()(); };
  return { ...window, push, answer };
}

test('a download that ends before the answer to its start is not shown as downloading', async () => {
  const { doc, settle, push, answer } = await openWithHeldDownload();
  push({ state: 'running', progress: { model: VOICES, done: 0, total: 28_000_000 } });
  await settle();
  push({ state: 'done', progress: { model: VOICES, done: 28_000_000, total: 28_000_000 } });
  await settle();
  answer();
  await settle();
  assert.equal(row(doc, VOICES).querySelector('[data-action="model-cancel"]') === null, true);
  assert.doesNotMatch(words(row(doc, VOICES)), /Downloading/);
});

test('a download that fails before the answer to its start still says why', async () => {
  const { doc, settle, push, answer } = await openWithHeldDownload();
  push({ state: 'failed', error: 'huggingface.co refused the download (HTTP 403)' });
  await settle();
  answer();
  await settle();
  assert.match(words(row(doc, VOICES)), /Download failed: huggingface.co refused the download \(HTTP 403\)/);
  assert.ok(row(doc, VOICES).querySelector('[data-action="model-download"]'));
});

test('a failed download\'s reason is shown without the core\'s kind of error', async () => {
  const { doc, settle, push, answer } = await openWithHeldDownload();
  answer();
  await settle();
  push({ state: 'failed', error: 'ModelError: no network' });
  await settle();
  assert.match(words(row(doc, VOICES)), /Download failed: no network/);
  assert.doesNotMatch(words(row(doc, VOICES)), /ModelError/);
});

// Download again through the sheet; its answer waits for `answer()`.
async function downloadAgain({ doc, settle }) {
  press(doc, VOICES, 'model-download');
  await settle();
  sheet(doc).querySelector('[data-action="download"]').click();
  await settle();
}

test('a job id the core gives again, after a job that ended before its answer, shows as downloading', async () => {
  const window = await openWithHeldDownload();
  const { doc, settle, push, answer } = window;
  push({ state: 'running', progress: { model: VOICES, done: 0, total: 28_000_000 } });
  push({ state: 'done', progress: { model: VOICES, done: 28_000_000, total: 28_000_000 } });
  await settle();
  answer();
  await settle();
  // The core started again and numbers its jobs from the start: the next download is 77 too.
  await downloadAgain(window);
  answer();
  await settle();
  assert.match(words(row(doc, VOICES)), /Downloading/);
  assert.ok(row(doc, VOICES).querySelector('[data-action="model-cancel"]'));
});

test('a job heard early whose answer came before its end leaves nothing behind for the next job of that id', async () => {
  const window = await openWithHeldDownload();
  const { doc, settle, push, answer } = window;
  push({ state: 'running', progress: { model: VOICES, done: 0, total: 28_000_000 } });
  await settle();
  answer();
  await settle();
  push({ state: 'cancelled', progress: { model: VOICES } });
  await settle();
  await downloadAgain(window);
  answer();
  await settle();
  assert.match(words(row(doc, VOICES)), /Downloading/);
});

test('a file the core refused says why, and a fresh download is offered (SAT-7)', async () => {
  const problem = "/fake-core/models/parakeet-ultra-Q8_0/parakeet-ultra-Q8_0.gguf failed its check: its sha256 differs from the catalogue's";
  const refused = inner => ({ ...inner, call: async (method, params) => {
    const answer = await inner.call(method, params);
    if (method === 'models.list') answer.models[0] = { ...answer.models[0], installed: false, where: null, path: null, problem };
    return answer;
  } });
  const { doc } = await startInFakeWindow({ hash: '#/settings/transcription', overrides: { settings }, wrap: refused });
  assert.match(words(row(doc, SPEECH)), /Refused/);
  assert.ok(words(row(doc, SPEECH)).includes(problem));
  assert.match(words(row(doc, SPEECH).querySelector('[data-action="model-download"]')), /Download again/);
});

test('a download that stopped part way says how much is kept, and offers to resume (MOD-4)', async () => {
  const partial = inner => ({ ...inner, call: async (method, params) => {
    const answer = await inner.call(method, params);
    if (method === 'models.list') answer.models = answer.models.map(m => (m.id === VOICES ? { ...m, downloaded: 7_000_000 } : m));
    return answer;
  } });
  const { doc } = await startInFakeWindow({ hash: '#/settings/transcription', overrides: { settings }, wrap: partial });
  assert.match(words(row(doc, VOICES)), /7 MB of 28 MB downloaded/);
  assert.match(words(row(doc, VOICES).querySelector('[data-action="model-download"]')), /Resume download/);
});

test('the words follow the page\'s language (UI-14)', async () => {
  const { doc } = await startInFakeWindow({ hash: '#/settings/transcription', overrides: { settings }, core: { settings: { language: 'es' } } });
  assert.match(words(row(doc, SPEECH)), /Modelo de voz/);
  assert.match(words(row(doc, VOICES)), /Sin instalar/);
});

test('the model step for first-run setup lists the models with the same download (MOD-6)', async () => {
  const held = heldCore({ state: ['no-model'] });
  const { app } = await startInFakeWindow({ hash: '#/', fakeCore: held.core });
  const doc = app.doc;
  const host = doc.createElement('div');
  doc.body.append(host);
  const step = settings.mountModelStep(host, app);
  await held.settle();
  assert.deepEqual([...host.querySelectorAll('[data-model]')].map(node => node.dataset.model), [SPEECH, 'Nemotron-3-Diarization-Q8_0', 'sherpa-onnx-pyannote-segmentation-3-0', VOICES]);
  assert.match(words(host.querySelector(`[data-model="${SPEECH}"]`)), /Not installed/);
  host.querySelector(`[data-model="${SPEECH}"] [data-action="model-download"]`).click();
  await held.settle();
  assert.match(words(doc.querySelector('.sheet')), /licence CC-BY-4\.0/);
  step.unmount();
  assert.equal(host.children.length, 0);
});
