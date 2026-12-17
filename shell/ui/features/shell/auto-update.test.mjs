// The idle auto-updater as the window shows it: the quiet "Update ready" banner while a verified
// update waits for an idle window, "Updated to version X" after the swap (until dismissed), the
// window quitting for an automatic install as it does for the button, and no error shown for
// an automatic step that was deferred or failed. updater.status is the core's (service.py):
// `auto` and `completed` beside the fields the button uses.
import test from 'node:test';
import assert from 'node:assert/strict';
import * as settings from '../settings/settings.js';
import { startInFakeWindow } from '../../testing/shell-window.js';

const words = node => node?.textContent.replace(/\s+/g, ' ').trim() ?? null;
const DISMISSED = 'escuchito-updated-dismissed';

function updaterCore(extra = {}) {
  let status = {
    current_version: '1.2.0', state: 'idle', last_checked_at: null, available: null, error: null,
    check_job_id: null, install_job_id: null, progress: null, blocked_reason: null,
    install_eligible: true, install_ineligible_reason: null,
    auto: { enabled: true, state: 'idle', version: null, last_error: null, retry_at: null, rejected_version: null },
    completed: null,
    ...extra,
  };
  const asked = { status: 0 };
  return {
    asked,
    set(next) { status = { ...status, ...next }; },
    auto(next) { status = { ...status, auto: { ...status.auto, ...next } }; },
    handlers: {
      'updater.status': () => { asked.status += 1; return structuredClone(status); },
      'updater.check': () => ({ started: false, throttled: true, status: structuredClone(status) }),
    },
  };
}

const banner = (doc, id) => doc.querySelector(`.banner[data-state="${id}"]`);

test('a verified update waiting for an idle window shows the quiet Update ready banner, in English and Spanish', async () => {
  for (const [language, title, body] of [
    ['en', 'Update ready', 'Escuchito will restart to install version 1.3.0 next time it is idle.'],
    ['es', 'Actualización lista', 'Escuchito se reiniciará para instalar la versión 1.3.0 la próxima vez que esté inactivo.'],
  ]) {
    const core = updaterCore();
    core.auto({ state: 'ready', version: '1.3.0' });
    const { doc, banners } = await startInFakeWindow({ hash: '#/home', core: { handlers: core.handlers, settings: { language } } });
    assert.deepEqual(banners(), ['update-ready'], language);
    const shown = banner(doc, 'update-ready');
    assert.equal(shown.className, 'banner banner-info');
    assert.equal(words(shown.querySelector('.banner-title')), title);
    assert.equal(words(shown.querySelector('.banner-body')), body);
    assert.equal(shown.querySelector('button'), null, 'nothing to decide');
    assert.equal(shown.getAttribute('role'), null, 'not an alert');
  }
});

test('no Update ready banner while the setting is off, idle, downloading or installing', async () => {
  for (const auto of [
    { enabled: false, state: 'off', version: null },
    { state: 'idle' },
    { state: 'downloading', version: '1.3.0' },
    { state: 'installing', version: '1.3.0' },
    { state: 'ready', version: null },
  ]) {
    const core = updaterCore();
    core.auto(auto);
    const { banners } = await startInFakeWindow({ hash: '#/home', core: { handlers: core.handlers } });
    assert.deepEqual(banners(), [], JSON.stringify(auto));
  }
});

test('the banner appears when the background download ends: the window asks for a fresh status', async () => {
  const core = updaterCore();
  core.auto({ state: 'downloading', version: '1.3.0' });
  const { app, settle, banners } = await startInFakeWindow({ hash: '#/home', core: { handlers: core.handlers } });
  assert.deepEqual(banners(), []);
  core.auto({ state: 'ready', version: '1.3.0' });
  const before = core.asked.status;
  app.events.emit('job_progress', { job_id: 4, kind: 'updater.auto_download', state: 'running', progress: { stage: 'downloading' } });
  await settle();
  assert.equal(core.asked.status, before, 'progress alone asks nothing');
  app.events.emit('job_progress', { job_id: 4, kind: 'updater.auto_download', state: 'done', result: { ready: true, version: '1.3.0' } });
  await settle();
  assert.deepEqual(banners(), ['update-ready']);
});

test('after the swap, Updated to version X shows until dismissed and stays dismissed', async () => {
  const core = updaterCore({ current_version: '1.3.0', completed: { from_version: '1.2.0', version: '1.3.0' } });
  const stored = {};
  const { doc, settle, banners } = await startInFakeWindow({ hash: '#/home', core: { handlers: core.handlers }, stored });
  assert.deepEqual(banners(), ['update-done']);
  const shown = banner(doc, 'update-done');
  assert.equal(words(shown.querySelector('.banner-title')), 'Updated to version 1.3.0');
  assert.equal(words(shown.querySelector('.banner-body')), 'Escuchito installed the update and restarted.');
  const dismiss = shown.querySelector('button');
  assert.equal(words(dismiss), 'Dismiss');
  dismiss.click();
  await settle();
  assert.deepEqual(banners(), []);
  assert.equal(stored[DISMISSED], '1.3.0');

  const again = await startInFakeWindow({ hash: '#/home', core: { handlers: core.handlers }, stored });
  assert.deepEqual(again.banners(), [], 'a window opened again does not repeat it');

  const later = updaterCore({ current_version: '1.4.0', completed: { from_version: '1.3.0', version: '1.4.0' } });
  const next = await startInFakeWindow({ hash: '#/home', core: { handlers: later.handlers, settings: { language: 'es' } }, stored });
  assert.deepEqual(next.banners(), ['update-done'], 'the next update is told again');
  assert.equal(words(banner(next.doc, 'update-done').querySelector('.banner-title')), 'Actualizado a la versión 1.4.0');
  assert.equal(words(banner(next.doc, 'update-done').querySelector('button')), 'Descartar');
});

test('an automatic install quits the window as the button does; a deferred one only refreshes, with no error', async () => {
  const core = updaterCore({ state: 'available' });
  core.auto({ state: 'ready', version: '1.3.0' });
  let quits = 0;
  const { doc, app, settle } = await startInFakeWindow({
    hash: '#/settings/general', overrides: { settings }, core: { handlers: core.handlers },
    native: { quit_app: () => { quits += 1; return null; } },
  });
  const before = core.asked.status;
  app.events.emit('job_progress', { job_id: 9, kind: 'updater.install', state: 'done', result: { deferred: true, reason: 'busy', version: '1.3.0' } });
  await settle();
  assert.equal(quits, 0);
  assert.ok(core.asked.status > before, 'a deferral asks for a fresh status');
  assert.equal(doc.querySelector('[data-update-error]'), null);
  assert.equal(doc.querySelectorAll('.toast').length, 0, 'no error toast for an automatic step');

  app.events.emit('job_progress', { job_id: 10, kind: 'updater.install', state: 'running', progress: { stage: 'installing', version: '1.3.0', done: 1, total: 1 } });
  app.events.emit('job_progress', { job_id: 10, kind: 'updater.install', state: 'done', result: { ready_to_quit: true, version: '1.3.0' } });
  await settle();
  assert.equal(quits, 1);
});
