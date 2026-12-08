// In-app updater UI tests: Settings -> General card, top bar badge pill,
// EN + es_MX i18n parity, active recording refusal guard, download progress, and quit handoff.
import test from 'node:test';
import assert from 'node:assert/strict';
import * as settings from './settings.js';
import { startInFakeWindow } from '../../testing/shell-window.js';

const words = node => node?.textContent.replace(/\s+/g, ' ').trim() ?? null;

const SAMPLE_RELEASE = Object.freeze({
  bundle_id: 'com.escuchito.desktop',
  version: '1.3.0',
  build: 10300,
  min_os_version: '26.0',
  arch: ['arm64'],
  filename: 'Escuchito-v1.3.0-arm64.zip',
  url: 'https://github.com/jn04dev/JN-App-Development/releases/download/escuchito-v1.3.0/Escuchito-v1.3.0-arm64.zip',
  sha256: 'a'.repeat(64),
  size_bytes: 44_000_000,
  release_notes: 'Signed Ed25519 in-app updates.\nFaster sync.',
  published_at: '2026-12-08T19:00:00Z',
  key_id: 'ed25519-3dc5df4779a9658e',
});

function withAvailableRelease(extraStatus = {}) {
  let state = {
    current_version: '1.2.0',
    state: 'available',
    last_checked_at: '2026-12-08T19:00:00Z',
    available: { ...SAMPLE_RELEASE },
    error: null,
    check_job_id: null,
    install_job_id: null,
    progress: null,
    blocked_reason: null,
    install_eligible: true,
    install_ineligible_reason: null,
    ...extraStatus,
  };
  return {
    getState: () => state,
    setState: next => { state = { ...state, ...next }; },
    handlers: {
      'updater.status': () => ({ ...state }),
      'updater.check': () => ({ started: false, status: { ...state } }),
    },
  };
}

test('Settings -> General shows installed version and Check for Updates in EN and es_MX', async () => {
  const enWin = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings } });
  assert.match(words(enWin.doc.querySelector('[data-setting="updates"] .update-summary')), /v1\.2\.0/);
  const checkBtn = enWin.doc.querySelector('[data-action="update-check"]');
  assert.equal(words(checkBtn), 'Check for Updates');
  checkBtn.click();
  await enWin.settle();
  assert.match(words(enWin.doc.querySelector('[data-setting="updates"] .update-summary')), /up to date/i);

  const esWin = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings }, core: { settings: { language: 'es' } } });
  assert.equal(words(esWin.doc.querySelector('[data-action="update-check"]')), 'Buscar actualizaciones');
  esWin.doc.querySelector('[data-action="update-check"]').click();
  await esWin.settle();
  assert.match(words(esWin.doc.querySelector('[data-setting="updates"] .update-summary')), /actualizado/i);
});

test('available update surfaces top bar pill, version, release notes, and active-recording refusal in EN and es_MX', async () => {
  const rel = withAvailableRelease();
  const { doc, core, app, settle } = await startInFakeWindow({
    hash: '#/home',
    overrides: { settings },
    core: { handlers: rel.handlers },
  });

  // Top bar pill is visible on home screen and clicking navigates to Settings -> General
  const pill = doc.querySelector('[data-action="update"]');
  assert.equal(pill.hidden, false);
  assert.equal(words(pill), 'Update v1.3.0');
  pill.click();
  await settle();
  assert.deepEqual(app.router.current(), { name: 'settings', section: 'general' });

  // Card shows version, release notes, and enabled Download & Install
  assert.match(words(doc.querySelector('.update-version')), /1\.3\.0/);
  assert.match(words(doc.querySelector('.update-notes')), /Signed Ed25519/);
  const installBtn = () => doc.querySelector('[data-action="update-install"]');
  assert.equal(installBtn().disabled, false);

  // Active recording blocks install with clear EN message
  core.force('recording');
  await settle();
  assert.equal(installBtn().disabled, true);
  assert.match(words(doc.querySelector('[data-update-blocked]')), /Finish active recording before installing update/);

  // Switch language to es_MX: pill, warning, and install button translate cleanly
  await core.call('settings.set', { values: { language: 'es' } });
  await settle();
  assert.equal(words(doc.querySelector('[data-action="update"]')), 'Actualizar v1.3.0');
  assert.match(words(doc.querySelector('[data-update-blocked]')), /Termina la grabación activa/);
  assert.equal(words(installBtn()), 'Descargar e instalar');

  // Ending recording re-enables install
  core.force('recording', false);
  await settle();
  assert.equal(installBtn().disabled, false);
});

test('downloading update renders progress bar, cancel button, and calls quit_app on ready_to_quit', async () => {
  const rel = withAvailableRelease();
  let quitCalled = 0;
  const { doc, app, settle } = await startInFakeWindow({
    hash: '#/settings/general',
    overrides: { settings },
    core: {
      handlers: {
        ...rel.handlers,
        'updater.install': () => ({ job_id: 77, version: '1.3.0' }),
        'updater.cancel': () => ({ cancelled: true }),
      },
    },
    native: {
      quit_app: () => { quitCalled += 1; return null; },
    },
  });

  doc.querySelector('[data-action="update-install"]').click();
  await settle();

  app.events.emit('job_progress', {
    job_id: 77,
    kind: 'updater.install',
    state: 'running',
    progress: { stage: 'downloading', version: '1.3.0', done: 22_000_000, total: 44_000_000 },
  });
  await settle();
  const bar = doc.querySelector('.update-progress progress');
  assert.ok(bar, 'progress bar rendered while downloading');
  assert.equal(bar.getAttribute('value'), '22000000');
  assert.ok(doc.querySelector('[data-action="update-cancel"]'));

  app.events.emit('job_progress', {
    job_id: 77,
    kind: 'updater.install',
    state: 'running',
    progress: { stage: 'verifying', version: '1.3.0', done: 44_000_000, total: 44_000_000 },
  });
  await settle();
  assert.match(words(doc.querySelector('.update-stage')), /Verifying release signature/);

  app.events.emit('job_progress', {
    job_id: 77,
    kind: 'updater.install',
    state: 'done',
    result: { ready_to_quit: true, version: '1.3.0' },
  });
  await settle();
  assert.equal(quitCalled, 1);
});

test('failed update surfaces alert error in Settings -> General', async () => {
  const rel = withAvailableRelease({ state: 'failed', available: null, error: 'Update manifest signature verification failed.' });
  const { doc } = await startInFakeWindow({
    hash: '#/settings/general',
    overrides: { settings },
    core: { handlers: rel.handlers },
  });
  const err = doc.querySelector('[data-update-error]');
  assert.ok(err);
  assert.match(words(err), /signature verification failed/i);
});
