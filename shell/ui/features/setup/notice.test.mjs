// The one-time notice of 1.0.0 (UI-12, C9): an existing user sees, on the first start of 1.0.0,
// what the changed consent text says; the setting notice_1_0_0_shown records that it was seen.
import test from 'node:test';
import assert from 'node:assert/strict';
import { keydown } from '../../testing/fake-dom.js';
import { startInFakeWindow } from '../../testing/shell-window.js';
import * as setup from './setup.js';
import { startSetup } from './setup-harness.mjs';

const existing = (settings = {}) => ({ settings: { notice_1_0_0_shown: false, ...settings } });
const start = (core, more = {}) => startInFakeWindow({ core, overrides: { setup }, ...more });
const sheets = doc => [...doc.querySelectorAll('.sheet')].filter(sheet => sheet.dataset.notice === '1.0.0');

test('an existing user sees the notice once at start: audio kept 30 days, voices labelled, the vault and JEV gone', async () => {
  for (const [language, kept, voices, gone] of [['en', /30 days/, /voices?\b[^.]*label/i, /vault[^.]*JEV|JEV[^.]*vault/i], ['es', /30 días/, /voces[^.]*(etiquet|identific)/i, /bóveda[^.]*JEV|JEV[^.]*bóveda/i]]) {
    const { doc } = await start(existing({ language }));
    const shown = sheets(doc);
    assert.equal(shown.length, 1, language);
    const text = shown[0].querySelector('.sheet-body').textContent;
    assert.match(text, kept, language);
    assert.match(text, voices, language);
    assert.match(text, gone, language);
    assert.equal(shown[0].getAttribute('role'), 'dialog');
  }
});

test('its OK records that it was seen, and it does not come back in this window', async () => {
  const { doc, core, settle } = await start(existing());
  sheets(doc)[0].querySelector('[data-action="ok"]').click();
  await settle();
  assert.equal(core.settings().notice_1_0_0_shown, true);
  assert.equal(sheets(doc).length, 0);
  // A later status, even one that still says not seen (a save the core has not yet taken).
  core.force('recording');
  await settle();
  assert.equal(sheets(doc).length, 0);
});

test('closing it by Esc or its close button records it too', async () => {
  for (const close of [doc => keydown(doc.body, 'Escape'), doc => sheets(doc)[0].querySelector('.sheet-close').click()]) {
    const { doc, core, settle } = await start(existing());
    close(doc);
    await settle();
    assert.equal(sheets(doc).length, 0);
    assert.equal(core.settings().notice_1_0_0_shown, true);
  }
});

test('it is not shown once seen, nor over first-run setup', async () => {
  assert.equal(sheets((await start({ settings: { notice_1_0_0_shown: true } })).doc).length, 0);
  const firstRun = await start({ state: ['onboarding'] });
  assert.equal(sheets(firstRun.doc).length, 0, 'not over setup');
});

// 0.2.10's "Do this later" left consent given and setup unfinished at its step 7. That user
// resumes 1.0.0's setup past consent, so never reads the changed consent text: the notice is
// due once setup finishes, and only its close records it.
test('a 0.2.10 user who left setup unfinished, past consent, sees the notice once Finish brings the home', async () => {
  const { doc, root, core, settle } = await start({ state: ['onboarding'], settings: { consent_accepted: true, onboarding_step: 7, onboarding_complete: false, notice_1_0_0_shown: false } });
  assert.equal(sheets(doc).length, 0, 'not over setup');
  doc.querySelector('[data-action="finish"]').click();
  await settle();
  assert.equal(root.dataset.route, 'home');
  assert.equal(sheets(doc).length, 1, 'the notice over the home');
  assert.equal(core.settings().notice_1_0_0_shown, false, 'not seen until it is closed');
  sheets(doc)[0].querySelector('[data-action="ok"]').click();
  await settle();
  assert.deepEqual([sheets(doc).length, core.settings().notice_1_0_0_shown], [0, true]);
});

test('a new user who walked from the consent step to Finish has the notice recorded, and never sees it', async () => {
  const { doc, root, core, press, tick, settle } = await startSetup({ core: { state: ['onboarding'], settings: { notice_1_0_0_shown: false } } });
  await tick('consent');
  await press('next');
  await tick('announcement');
  for (let step = 0; step < 5; step += 1) await press('next');
  await press('finish');
  await settle();
  assert.equal(root.dataset.route, 'home');
  assert.deepEqual([sheets(doc).length, core.settings().notice_1_0_0_shown], [0, true]);
});

test('a notice whose save the core refused is not marked seen, so the next start shows it again', async () => {
  const wrap = core => ({ ...core, call: (method, params) => (method === 'settings.set' ? Promise.reject(new Error('OSError: settings could not be written')) : core.call(method, params)) });
  const { doc, core, settle } = await start(existing(), { wrap });
  sheets(doc)[0].querySelector('[data-action="ok"]').click();
  await settle();
  assert.equal(core.settings().notice_1_0_0_shown, false);
  assert.match(doc.querySelector('.toast-error').textContent, /could not be written/);
  assert.equal(sheets((await start({ settings: core.settings() })).doc).length, 1);
});
