// What the old front end's tests assert about setup, carried to the new setup page (L22's card;
// L23 removes the old files once each assertion has a home here). The old file and line, then
// the test below that carries it:
//
//   settings-save.test.mjs:13-17  writes are sent one at a time, in order    "writes stay ordered"
//   settings-save.test.mjs:18-23  a failed write keeps its value; a retry     "a failed write keeps"
//                                 sends it and clears the failure
//   settings-save.test.mjs:24-26  a write that completes does not clear       "an invalid draft survives"
//                                 another, invalid draft
//   feedback.test.mjs:19          with onboarding complete the library       "onboarding complete shows"
//                                 shows, not setup
import test from 'node:test';
import assert from 'node:assert/strict';
import { startSetup } from './setup-harness.mjs';
import { startInFakeWindow } from '../../testing/shell-window.js';
import * as setup from './setup.js';

// A bridge that holds each settings.set until the test lets it go, and records what was sent.
function holdingSettings({ refuse = () => false } = {}) {
  const sent = [];
  const held = [];
  const wrap = core => ({ ...core, call: (method, params) => {
    if (method !== 'settings.set') return core.call(method, params);
    sent.push(params.values);
    return new Promise((resolve, reject) => held.push(() => (refuse(params.values) ? reject(new Error('ValueError: refused for the test')) : core.call(method, params).then(resolve, reject))));
  } });
  return { wrap, sent, release: () => held.shift()?.() };
}

test('writes stay ordered: a second save waits until the first has answered (settings-save.test.mjs:13-17)', async () => {
  const bridge = holdingSettings();
  const { core, page, press, tick, settle } = await startSetup({ core: { state: ['onboarding'] }, wrap: bridge.wrap });
  await tick('consent');
  page().querySelector('[data-language="es"]').click();
  await settle();
  await press('next');
  assert.deepEqual(bridge.sent, [{ language: 'es' }], 'Next waits behind the language');
  bridge.release();
  await settle();
  assert.deepEqual(bridge.sent, [{ language: 'es' }, { consent_accepted: true, onboarding_step: 2 }]);
  bridge.release();
  await settle();
  assert.deepEqual([core.settings().language, core.settings().consent_accepted, core.settings().onboarding_step], ['es', true, 2]);
});

test('a failed write keeps its value for retry, and the retry sends it and clears the failure (settings-save.test.mjs:18-23)', async () => {
  let fail = true;
  const bridge = holdingSettings({ refuse: () => fail });
  const { core, page, step, press, type, settle } = await startSetup({ core: { state: ['onboarding'], settings: { consent_accepted: true, onboarding_step: 5 } }, wrap: bridge.wrap });
  await type('folder', '/new/folder');
  await press('next');
  bridge.release();
  await settle();
  assert.deepEqual([step(), page().querySelector('input[name="folder"]').value, core.settings().transcripts_dir], ['folder', '/new/folder', '/fake-core/export']);
  assert.equal(page().querySelector('[data-action="next"]').disabled, false, 'Next is ready for the retry');
  fail = false;
  await press('next');
  bridge.release();
  await settle();
  assert.deepEqual([step(), core.settings().transcripts_dir], ['model', '/new/folder']);
});

test('an invalid draft survives a write that completes (settings-save.test.mjs:24-26)', async () => {
  const bridge = holdingSettings({ refuse: values => 'transcripts_dir' in values });
  const { page, step, press, type, settle } = await startSetup({ core: { state: ['onboarding'], settings: { consent_accepted: true, onboarding_step: 5 } }, wrap: bridge.wrap });
  await type('folder', '/refused/folder');
  await press('next');
  bridge.release();
  await settle();
  page().querySelector('[data-language="es"]').click();
  await settle();
  bridge.release();
  await settle();
  assert.equal(page().querySelector('h1').textContent, 'Configura Escuchito', 'the language write completed');
  assert.deepEqual([step(), page().querySelector('input[name="folder"]').value], ['folder', '/refused/folder']);
});

test('onboarding complete shows the library, not setup (feedback.test.mjs:19)', async () => {
  const { root, mounted, doc } = await startInFakeWindow({ overrides: { setup } });
  assert.equal(root.dataset.route, 'home');
  assert.equal(doc.querySelector('[data-slot="page"]').hidden, true);
  assert.ok(mounted.some(([fn, slot]) => fn === 'library.mountRecent' && slot === 'recent'));
});

test('a save answered after its page was remounted does not draw over the new page', async () => {
  const bridge = holdingSettings();
  const { doc, page, step, press, tick, settle } = await startSetup({ core: { state: ['onboarding', 'no-model'] }, wrap: bridge.wrap });
  await tick('consent');
  await press('next');
  const before = page().querySelector('.setup');
  doc.querySelector('[data-state="no-model"] button').click();   // remounts the page (L16 row 1)
  await settle();
  const fresh = page().querySelector('.setup');
  assert.ok(fresh !== before, 'the page was remounted');
  bridge.release();
  await settle();
  assert.ok(page().querySelector('.setup') === fresh, 'the old page did not draw');
  assert.equal(page().querySelectorAll('.setup').length, 1);
  assert.equal(step(), 'consent');
  await press('next');
  bridge.release();
  await settle();
  assert.equal(step(), 'announcement', 'the new page goes on');
});

// The banner's action remounts the page while a save of the old page still waits its turn; the
// new page's saves join the same queue, so the core takes them in the order they were made.
test('writes stay ordered across a remount of the page: the new page\'s save waits behind the old page\'s', async () => {
  const bridge = holdingSettings();
  const { core, doc, page, step, press, type, settle } = await startSetup({ core: { state: ['onboarding', 'no-model'], settings: { consent_accepted: true, onboarding_step: 5 } }, wrap: bridge.wrap });
  assert.equal(step(), 'folder');
  await type('folder', '/new/folder');
  page().querySelector('[data-language="es"]').click();   // held by the bridge
  await settle();
  await press('next');   // waits behind the language
  doc.querySelector('[data-state="no-model"] button').click();   // remounts the page (L16 row 1)
  await settle();
  assert.equal(step(), 'model');
  await press('next');
  assert.deepEqual(bridge.sent, [{ language: 'es' }], 'the new page\'s Next waits behind the old page\'s saves');
  for (let n = 0; n < 3; n += 1) { bridge.release(); await settle(); }
  assert.deepEqual(bridge.sent, [{ language: 'es' }, { transcripts_dir: '/new/folder', onboarding_step: 6 }, { onboarding_step: 7 }]);
  assert.equal(core.settings().onboarding_step, 7);
  assert.equal(bridge.sent.filter(values => 'transcripts_dir' in values).length, 1, 'the folder is sent once');
});
