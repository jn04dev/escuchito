// W16 (plan Appendix A): Record or an import before consent is accepted. 0.2.10 checks first and
// shows an error toast in the app's language (`recordingNeedsConsent`); nothing is recorded or
// imported. setup.checkConsent(app) is that check, for the record control and import (L21) to
// call before `start_capture` and `ingest_paths`.
import test from 'node:test';
import assert from 'node:assert/strict';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { checkConsent } from './setup.js';
import en from '../../i18n/setup.en.js';
import es from '../../i18n/setup.es.js';

function counting() {
  const calls = [];
  return { calls, wrap: core => ({ ...core, call: (method, params) => { calls.push(method); return core.call(method, params); } }) };
}

test('before consent, the check says so in the app\'s language as an error toast, and asks the core nothing', async () => {
  for (const [language, words] of [['en', en], ['es', es]]) {
    const bridge = counting();
    const { app, doc } = await startInFakeWindow({ core: { state: ['onboarding'], settings: { language } }, wrap: bridge.wrap });
    const before = bridge.calls.length;
    assert.equal(checkConsent(app), false);
    assert.equal(doc.querySelector('.toast-error .toast-text').textContent, words.recordingNeedsConsent);
    assert.equal(bridge.calls.length, before, language);
  }
  assert.match(en.recordingNeedsConsent, /consent/i);
});

test('with consent given, the check passes and shows nothing', async () => {
  const { app, doc } = await startInFakeWindow();
  assert.equal(checkConsent(app), true);
  assert.equal(doc.querySelectorAll('.toast').length, 0);
});

test('before the core has said anything, the check leaves the decision to the core', async () => {
  const toasts = [];
  const app = { state: { settings: () => null }, toast: (...shown) => toasts.push(shown), i18n: { forModule: () => key => key } };
  assert.equal(checkConsent(app), true);
  assert.deepEqual(toasts, []);
});
