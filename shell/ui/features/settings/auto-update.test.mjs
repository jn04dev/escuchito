// Settings -> General: the switch "Install updates automatically" (`auto_update_when_idle`, on
// by default) under the updates panel, with its one-line explanation, saved at once like every
// setting (form.js); and the panel's one quiet line about what the idle auto-updater is doing.
import test from 'node:test';
import assert from 'node:assert/strict';
import * as settings from './settings.js';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { FakeEvent } from '../../testing/fake-dom.js';
import { refuse } from '../../testing/fake-library.js';

const words = node => node?.textContent.replace(/\s+/g, ' ').trim() ?? null;
const toggleOf = doc => doc.querySelector('#settings-auto-update');
const rowOf = doc => doc.querySelector('[data-setting="auto_update_when_idle"]');
const flip = (control, value) => {
  control.focus();
  control.checked = value;
  control.dispatchEvent(new FakeEvent('change', { bubbles: true }));
};

const RELEASE = Object.freeze({
  bundle_id: 'com.escuchito.desktop', version: '1.3.0', build: 10300, min_os_version: '26.0', arch: ['arm64'],
  filename: 'Escuchito-v1.3.0-arm64.zip', url: 'https://github.com/example/releases/download/v1.3.0/Escuchito-v1.3.0-arm64.zip',
  sha256: 'a'.repeat(64), size_bytes: 44_000_000, release_notes: 'Notes.', published_at: '2026-12-08T19:00:00Z', key_id: 'ed25519-test',
});

function withAuto(auto, extra = {}) {
  const status = {
    current_version: '1.2.0', state: 'idle', last_checked_at: null, available: null, error: null,
    check_job_id: null, install_job_id: null, progress: null, blocked_reason: null,
    install_eligible: true, install_ineligible_reason: null, completed: null,
    auto: { enabled: true, state: 'idle', version: null, last_error: null, retry_at: null, rejected_version: null, ...auto },
    ...extra,
  };
  return {
    'updater.status': () => structuredClone(status),
    'updater.check': () => ({ started: false, throttled: true, status: structuredClone(status) }),
  };
}

test('the switch is on by default, sits under the updates panel and says what it does', async () => {
  const { doc } = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings } });
  const toggle = toggleOf(doc);
  assert.equal(toggle.checked, true);
  assert.equal(toggle.getAttribute('role'), 'switch');
  assert.equal(words(rowOf(doc).querySelector('.setting-label')), 'Install updates automatically');
  assert.equal(words(rowOf(doc).querySelector('.setting-help')),
    'When Escuchito is idle, it downloads and verifies updates, then restarts to install them. It never restarts during a recording, a transcription or a sync.');
  assert.equal(toggle.getAttribute('aria-describedby'), rowOf(doc).querySelector('.setting-help').id);
  const order = [...doc.querySelectorAll('[data-setting]')].map(row => row.dataset.setting);
  assert.deepEqual(order.slice(order.indexOf('updates'), order.indexOf('updates') + 2), ['updates', 'auto_update_when_idle']);
});

test('the switch speaks Mexican Spanish', async () => {
  const { doc } = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings }, core: { settings: { language: 'es' } } });
  assert.equal(words(rowOf(doc).querySelector('.setting-label')), 'Instalar actualizaciones automáticamente');
  assert.match(words(rowOf(doc).querySelector('.setting-help')), /^Cuando Escuchito esté inactivo, descargará y verificará las actualizaciones/);
});

test('turning it off saves at once and says Saved; on again likewise', async () => {
  const { doc, core, settle } = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings } });
  flip(toggleOf(doc), false);
  await settle();
  assert.equal(core.settings().auto_update_when_idle, false);
  assert.equal(words(rowOf(doc).querySelector('.setting-status')), 'Saved');
  assert.equal(toggleOf(doc).checked, false);
  flip(toggleOf(doc), true);
  await settle();
  assert.equal(core.settings().auto_update_when_idle, true);
});

test('a core that holds it off shows it off', async () => {
  const { doc } = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings }, core: { settings: { auto_update_when_idle: false } } });
  assert.equal(toggleOf(doc).checked, false);
});

test('a refused save says why and puts the switch back', async () => {
  const refusing = { 'settings.set': () => refuse('ValueError', 'settings could not be written') };
  const { doc, settle } = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings }, core: { handlers: refusing } });
  flip(toggleOf(doc), false);
  await settle();
  assert.equal(words(rowOf(doc).querySelector('.setting-status')), 'Not saved: settings could not be written');
  assert.equal(toggleOf(doc).checked, true);
});

test('the updates panel says quietly what the automatic updater is doing', async () => {
  const cases = [
    [{ state: 'downloading', version: '1.3.0' }, {}, 'Downloading version 1.3.0 in the background…'],
    [{ state: 'ready', version: '1.3.0' }, {}, 'Version 1.3.0 is ready. Escuchito will restart to install it next time it is idle.'],
    [{ state: 'idle', rejected_version: '1.3.0', last_error: 'Version 1.3.0 failed verification and will not be installed automatically.' },
      { state: 'available', available: RELEASE }, 'Version 1.3.0 did not pass verification, so it will not be installed automatically.'],
    [{ state: 'waiting', version: '1.3.0', last_error: 'Download of version 1.3.0 failed: timed out', retry_at: '2026-12-16T12:00:00Z' },
      { state: 'available', available: RELEASE }, 'The last automatic update attempt did not finish. Escuchito will try again later.'],
  ];
  for (const [auto, extra, line] of cases) {
    const { doc } = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings }, core: { handlers: withAuto(auto, extra) } });
    const shown = doc.querySelector('[data-update-auto]');
    assert.equal(words(shown), line, auto.state);
    assert.equal(shown.getAttribute('role'), 'status', 'quiet, never an alert');
    assert.equal(doc.querySelector('[data-update-error]'), null, 'no error box for an automatic attempt');
  }
});

test('the quiet line in Spanish, and none while the setting is off or there is nothing to say', async () => {
  const es = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings }, core: { settings: { language: 'es' }, handlers: withAuto({ state: 'ready', version: '1.3.0' }) } });
  assert.equal(words(es.doc.querySelector('[data-update-auto]')),
    'La versión 1.3.0 está lista. Escuchito se reiniciará para instalarla la próxima vez que esté inactivo.');
  for (const auto of [{ enabled: false, state: 'off', last_error: 'x' }, { state: 'idle' }, { state: 'installing', version: '1.3.0' }]) {
    const { doc } = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings }, core: { handlers: withAuto(auto) } });
    assert.equal(doc.querySelector('[data-update-auto]'), null, JSON.stringify(auto));
  }
});
