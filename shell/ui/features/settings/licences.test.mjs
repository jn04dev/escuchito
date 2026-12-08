// Licences (PKG-3, SAT-30, deferred L14 row 2): the screen lists every component of the shipped
// notices' index, the app's and the models', and opens each notice in full; a notice that cannot
// be read says so.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as settings from './settings.js';
import { mountLicences } from './licences.js';
import { startInFakeWindow } from '../../testing/shell-window.js';

const LICENCES = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', '..', 'third_party', 'licences');
const INDEX = JSON.parse(fs.readFileSync(path.join(LICENCES, 'index.json'), 'utf8'));
const words = node => node?.textContent.replace(/\s+/g, ' ').trim() ?? null;
const fromDisk = async name => fs.readFileSync(path.join(LICENCES, name), 'utf8');

async function openLicences({ read = fromDisk, language = 'en' } = {}) {
  const window = await startInFakeWindow({ hash: '#/', core: { settings: { language } } });
  const ctx = { app: window.app, t: window.app.i18n.forModule('settings'), h: window.app.h, icon: window.app.icon, doc: window.doc, kept: new Map() };
  const host = window.doc.createElement('div');
  window.doc.body.append(host);
  const reads = [];
  const screen = mountLicences(host, ctx, { read: name => { reads.push(name); return read(name); } });
  await window.settle();
  return { ...window, host, screen, reads };
}
const component = (host, id) => host.querySelector(`[data-licence="${id}"]`);

test('the Licences section is a page of Settings', async () => {
  const { doc } = await startInFakeWindow({ hash: '#/settings/licences', overrides: { settings } });
  assert.equal(words(doc.querySelector('.settings-section h2')), 'Licences');
  assert.ok(doc.querySelector('.settings-section .licences'));
});

test('every component the index lists is shown, the app\'s apart from the models\' (deferred L14 row 2)', async () => {
  const { host, reads } = await openLicences();
  assert.equal(reads[0], 'index.json');
  const shown = [...host.querySelectorAll('[data-licence]')].map(node => node.dataset.licence);
  assert.deepEqual([...shown].sort(), INDEX.components.map(c => c.id).sort());
  const inApp = [...host.querySelectorAll('.licences-app [data-licence]')].map(node => node.dataset.licence);
  const models = [...host.querySelectorAll('.licences-models [data-licence]')].map(node => node.dataset.licence);
  assert.deepEqual(models, INDEX.components.filter(c => c.kind === 'model').map(c => c.id));
  assert.deepEqual(inApp, INDEX.components.filter(c => c.kind !== 'model').map(c => c.id));
  for (const item of INDEX.components) {
    assert.match(words(component(host, item.id)), new RegExp(item.name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')));
    assert.ok(words(component(host, item.id)).includes(item.heading), `${item.id} shows its heading`);
  }
});

test('every item PKG-3 names is on the screen with its licence and credits (SAT-30)', async () => {
  const { host } = await openLicences();
  const text = id => words(component(host, id));
  assert.match(text('transcribe-cpp'), /MIT/);
  for (const part of ['ggml', 'silero_vad', 'miniz']) assert.match(text('transcribe-cpp'), new RegExp(part));
  assert.match(text('sherpa-onnx'), /Apache-2\.0/);
  assert.match(text('onnxruntime'), /ONNX Runtime/);
  assert.match(text('onnxruntime'), /MIT/);
  assert.match(text('parakeet-ultra'), /CC-BY-4\.0/);
  for (const credit of ['NVIDIA', 'Moondream', 'handy-computer']) assert.match(text('parakeet-ultra'), new RegExp(credit));
  assert.match(text('pyannote-segmentation-3-0'), /MIT/);
  assert.match(text('3dspeaker-campplus'), /Apache-2\.0/);
  assert.ok(text('3dspeaker-campplus').includes('CAM++ (iic/speech_campplus_sv_zh_en_16k-common_advanced, 3D-Speaker / Alibaba DAMO Academy), ONNX export by k2-fsa/sherpa-onnx'));
  assert.match(words(host.querySelector('.licences-models')), /also shows at its download/);
});

test('Show notice opens each of a component\'s files in full; Hide closes them (the long ONNX Runtime notices among them)', async () => {
  const { host, settle, reads } = await openLicences();
  const onnx = component(host, 'onnxruntime');
  const button = onnx.querySelector('[data-action="licence-toggle"]');
  assert.equal(button.getAttribute('aria-expanded'), 'false');
  assert.equal(reads.length, 1, 'a notice is read only when opened');
  button.click();
  await settle();
  assert.equal(button.getAttribute('aria-expanded'), 'true');
  const files = [...onnx.querySelectorAll('.licence-file')];
  assert.deepEqual(files.map(node => words(node.querySelector('.licence-file-name'))), ['onnxruntime/LICENSE', 'onnxruntime/ThirdPartyNotices.txt']);
  for (const [at, file] of files.entries()) {
    const expected = fs.readFileSync(path.join(LICENCES, INDEX.components.find(c => c.id === 'onnxruntime').files[at].path), 'utf8');
    assert.equal(file.querySelector('pre').textContent, expected);
  }
  assert.ok(files[1].querySelector('pre').textContent.length > 300_000);
  button.click();
  await settle();
  assert.equal(button.getAttribute('aria-expanded'), 'false');
  assert.equal(onnx.querySelector('.licence-file') === null, true);
});

test('an index that cannot be read says so, plainly', async () => {
  const { host } = await openLicences({ read: async () => { throw new Error('Refused to connect'); } });
  assert.match(words(host.querySelector('.licences-problem')), /The licence notices could not be read: Refused to connect/);
  assert.equal(host.querySelectorAll('[data-licence]').length, 0);
});

test('a notice that cannot be read says so where it would show', async () => {
  const { host, settle } = await openLicences({ read: async name => { if (name === 'index.json') return fromDisk(name); throw new Error('gone'); } });
  component(host, 'bleak').querySelector('[data-action="licence-toggle"]').click();
  await settle();
  assert.match(words(component(host, 'bleak').querySelector('.licence-file')), /could not be read: gone/);
});

test('the screen\'s own words are in the page\'s language; the notices stay as written', async () => {
  const { host } = await openLicences({ language: 'es' });
  assert.match(words(host.querySelector('.licences-app')), /Incluido en la aplicación/);
  assert.match(words(component(host, 'sherpa-onnx')), /Apache License 2\.0/);
});

test('the packaged window lets the screen read the app\'s own files, and no other origin (PKG-3, SAT-30)', () => {
  const conf = JSON.parse(fs.readFileSync(path.join(path.dirname(fileURLToPath(import.meta.url)), '..', '..', '..', 'src-tauri', 'tauri.conf.json'), 'utf8'));
  const directives = new Map(conf.app.security.csp.split(';').map(part => part.trim().split(/\s+/)).map(([name, ...sources]) => [name, sources.join(' ')]));
  assert.equal(directives.get('connect-src'), "'self' ipc: http://ipc.localhost");
});
