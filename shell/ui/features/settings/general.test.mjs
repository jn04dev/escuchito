// General (UI-13): the app's language and the appearance, each saved at once with visible
// feedback; the language kept apart from transcription in words (lesson L26).
import test from 'node:test';
import assert from 'node:assert/strict';
import * as settings from './settings.js';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { FakeEvent } from '../../testing/fake-dom.js';
import { refuse } from '../../testing/fake-library.js';

const words = node => node?.textContent.replace(/\s+/g, ' ').trim() ?? null;
// As a user does it: focus the control, then change it.
const change = (control, value) => {
  control.focus();
  if (control.type === 'radio' || control.type === 'checkbox') control.checked = value;
  else control.value = value;
  control.dispatchEvent(new FakeEvent('change', { bubbles: true }));
};
const statusOf = (doc, key) => doc.querySelector(`[data-setting="${key}"] .setting-status`);

// A fake core whose settings.set waits for `release()`.
function heldSettings() {
  const held = [];
  return {
    held,
    wrap: inner => ({ ...inner, call: (method, params) => (method === 'settings.set' ? new Promise(done => held.push(() => done(inner.call(method, params)))) : inner.call(method, params)) }),
    release: () => { while (held.length) held.shift()(); },
  };
}

test('General shows the language and the appearance the core holds, and says what language changes', async () => {
  const { doc } = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings }, core: { settings: { appearance: 'dark' } } });
  const language = doc.querySelector('#settings-language');
  assert.equal(language.value, 'en');
  assert.deepEqual([...language.querySelectorAll('option')].map(o => [o.getAttribute('value'), words(o)]), [['en', 'English'], ['es', 'Español']]);
  const radios = [...doc.querySelectorAll('[data-setting="appearance"] input[type="radio"]')];
  assert.deepEqual(radios.map(r => [r.value, r.checked]), [['system', false], ['light', false], ['dark', true]]);
  assert.match(words(doc.querySelector('[data-setting="language"] .setting-help')), /does not translate recordings/);
});

test('a new language saves at once, shows Saving then Saved, and the page speaks it', async () => {
  const hold = heldSettings();
  const { doc, core, settle } = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings }, wrap: hold.wrap });
  change(doc.querySelector('#settings-language'), 'es');
  await settle();
  assert.equal(words(statusOf(doc, 'language')), 'Saving…');
  assert.equal(core.settings().language, 'en');
  hold.release();
  await settle();
  assert.equal(core.settings().language, 'es');
  assert.equal(words(doc.querySelector('.settings h1')), 'Ajustes');
  assert.equal(doc.querySelector('#settings-language').value, 'es');
  assert.ok(doc.activeElement === doc.querySelector('#settings-language'), 'focus stays on the language');
});

test('a new appearance saves at once and says Saved', async () => {
  const { doc, core, settle } = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings } });
  change(doc.querySelector('[data-setting="appearance"] input[value="dark"]'), true);
  await settle();
  assert.equal(core.settings().appearance, 'dark');
  assert.equal(words(statusOf(doc, 'appearance')), 'Saved');
  assert.equal(statusOf(doc, 'appearance').dataset.state, 'saved');
});

test('a refused save says so with the core\'s reason, and the control goes back to the core\'s value', async () => {
  const refusing = { 'settings.set': () => refuse('ValueError', 'settings could not be written') };
  const { doc, settle } = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings }, core: { handlers: refusing } });
  change(doc.querySelector('[data-setting="appearance"] input[value="dark"]'), true);
  await settle();
  assert.equal(words(statusOf(doc, 'appearance')), 'Not saved: settings could not be written');
  assert.equal(statusOf(doc, 'appearance').dataset.state, 'failed');
  assert.equal(doc.querySelector('[data-setting="appearance"] input[value="light"]').checked, true);
  assert.equal(doc.querySelector('[data-setting="appearance"] input[value="dark"]').checked, false);
});

test('a change the core makes elsewhere shows here, but not while a save of this control is on its way', async () => {
  const hold = heldSettings();
  const { doc, core, app, settle } = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings }, wrap: hold.wrap });
  change(doc.querySelector('[data-setting="appearance"] input[value="dark"]'), true);
  await settle();
  // A status push from before the save lands while it waits: the choice stays.
  core.force('recording');
  await settle();
  assert.equal(doc.querySelector('[data-setting="appearance"] input[value="dark"]').checked, true);
  hold.release();
  await settle();
  core.force('recording', false);
  await settle();
  // Another window sets the appearance: it shows here.
  const set = app.rpc.call('settings.set', { values: { appearance: 'system' } });
  hold.release();
  await set;
  await settle();
  assert.equal(doc.querySelector('[data-setting="appearance"] input[value="system"]').checked, true);
});

test('two quick changes reach the core in order, and the last one wins', async () => {
  const hold = heldSettings();
  const { doc, core, settle } = await startInFakeWindow({ hash: '#/settings/general', overrides: { settings }, wrap: hold.wrap });
  change(doc.querySelector('[data-setting="appearance"] input[value="dark"]'), true);
  change(doc.querySelector('[data-setting="appearance"] input[value="system"]'), true);
  await settle();
  assert.equal(hold.held.length, 1, 'one save at a time');
  hold.release();
  await settle();
  hold.release();
  await settle();
  assert.equal(core.settings().appearance, 'system');
  assert.equal(words(statusOf(doc, 'appearance')), 'Saved');
});
