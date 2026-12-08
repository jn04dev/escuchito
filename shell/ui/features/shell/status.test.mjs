// What the core's `status` sets in the window: the language and the theme (FACTS 14), the
// language kept for a window opened while the core is down, and a reply that a newer push or
// the core's stop overtook (the bridge carries replies, pushes and the stop on separate paths).
// The theme menu's own `settings.set` replies never set the theme: only `status` does.
import test from 'node:test';
import assert from 'node:assert/strict';
import { createDocument } from '../../testing/fake-dom.js';
import { createFakeCore } from '../../testing/fake-core.js';
import { installFakeTauri } from '../../testing/fake-tauri.js';
import { startInFakeWindow as start } from '../../testing/shell-window.js';
import { DICTIONARIES, FEATURES } from '../../main.js';
import es from '../../i18n/shell.es.js';
import { strictDictionaries } from '../../testing/strict-i18n.js';
import { startShell } from './shell.js';
import { resolveTheme } from '../../theme.js';

test('the core\'s settings set the language and the theme, not the system\'s (FACTS 14)', async () => {
  const { doc, windowCalls } = await start({ core: { settings: { language: 'es', appearance: 'dark' } } });
  assert.equal(doc.documentElement.getAttribute('lang'), 'es');
  assert.equal(doc.documentElement.getAttribute('data-theme'), 'dark');
  assert.equal(doc.querySelector('input[data-search-input]').getAttribute('placeholder'), es.searchPlaceholder);
  assert.equal(doc.querySelector('[data-action="more"]').getAttribute('aria-label'), es.more);
  assert.ok(windowCalls.some(([call, value]) => call === 'setTheme' && value === 'dark'));
});

test('a status reply that a newer status push overtook is not applied over it', async () => {
  // The bridge carries replies and pushes on separate paths, so the start-up reply can arrive
  // after a push that the core sent later. Hold that reply until a newer push has landed.
  let release;
  const wrap = core => ({
    ...core,
    call(method, params) {
      if (method !== 'status' || release) return core.call(method, params);
      const reply = core.call(method, params);
      return new Promise(done => { release = () => done(reply); });
    },
  });
  const { doc, core, app, banners, settle, stored } = await start({ wrap });
  assert.ok(release, 'the start-up status reply is held');
  await core.call('settings.set', { values: { language: 'es', appearance: 'dark' } });
  core.force('transcription-stopped');
  await settle();
  const newer = () => ({
    lang: doc.documentElement.getAttribute('lang'), theme: doc.documentElement.getAttribute('data-theme'),
    stopped: app.state.status()?.transcription_stopped, banners: banners(), stored: stored['escuchito-language'],
  });
  const expected = { lang: 'es', theme: 'dark', stopped: true, banners: ['transcription-stopped'], stored: 'es' };
  assert.deepEqual(newer(), expected, 'the newer push is shown');
  release();
  await settle();
  assert.deepEqual(newer(), expected, 'the older reply, released late, changes nothing');
});

test('a status reply asked after a push is applied, though no push follows it', async () => {
  // After a push, the restart's own reply is all the window hears: the core's later pushes
  // are held back here, as when a push is lost or the core sends none.
  let muted = false;
  const wrap = core => ({ ...core, on: (name, fn) => core.on(name, payload => { if (name !== 'status' || !muted) fn(payload); }) });
  const { doc, core, banners, settle } = await start({ wrap });
  core.force('transcription-stopped');
  await settle();
  assert.deepEqual(banners(), ['transcription-stopped'], 'the push is shown');
  muted = true;
  doc.querySelector('[data-state="transcription-stopped"] button').click();
  await settle();
  assert.equal((await core.call('status')).transcription_stopped, false);
  assert.deepEqual(banners(), [], 'the reply to the restart\'s status ask is shown');
});

test('a status reply asked before the core stopped, landing after the stop, does not hide it', async () => {
  // The bridge hands a reply to its caller and tells the window the core ended on separate
  // paths, so the restart's status reply can land after `core-error`. No push follows the ask.
  let held = null;
  let muted = false;
  const wrap = core => ({
    ...core,
    on: (name, fn) => core.on(name, payload => { if (name !== 'status' || !muted) fn(payload); }),
    call(method, params) {
      if (method !== 'status' || !muted) return core.call(method, params);
      const reply = core.call(method, params);
      return new Promise(done => { held = () => done(reply); });
    },
  });
  const { doc, core, app, banners, settle } = await start({ wrap });
  core.force('transcription-stopped');
  await settle();
  muted = true;
  doc.querySelector('[data-state="transcription-stopped"] button').click();
  await settle();
  assert.ok(held, 'the restart\'s status reply is held');
  core.force('core-stopped');
  await settle();
  const seen = () => ({ coreStopped: app.state.coreStopped(), banners: banners() });
  assert.deepEqual(seen(), { coreStopped: true, banners: ['core-stopped'] }, 'the stop is shown');
  held();
  await settle();
  assert.deepEqual(seen(), { coreStopped: true, banners: ['core-stopped'] }, 'the older reply, landing after the stop, changes nothing');
});

// The theme menu, with the `settings.set` replies for the appearances in `held` kept back
// until `release(appearance)`, and the `status` pushes kept back while `pushes.hold` is true.
// `seen()` gives the theme drawn, the theme stored for the next start-up, and the core's own.
async function themeWindow(held) {
  const releases = new Map();
  const pushes = { hold: false, kept: [] };
  const wrap = core => ({
    ...core,
    on: (name, fn) => core.on(name, payload => { if (name === 'status' && pushes.hold) pushes.kept.push(() => fn(payload)); else fn(payload); }),
    call(method, params) {
      const appearance = params?.values?.appearance;
      if (method !== 'settings.set' || !held.includes(appearance)) return core.call(method, params);
      const reply = core.call(method, params);
      return new Promise(done => { releases.set(appearance, () => done(reply)); });
    },
  });
  const win = await start({ wrap });
  const { doc, core, stored } = win;
  const choose = id => {
    doc.querySelector('[data-action="theme"]').click();
    doc.querySelector(`.menu-item[data-id="${id}"]`).click();
  };
  const seen = async () => ({
    drawn: doc.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light',
    stored: stored['escuchito-theme'],
    core: resolveTheme((await core.call('settings.get')).appearance, false),
  });
  const release = appearance => releases.get(appearance)();
  return { ...win, choose, seen, release, pushes };
}

test('an older theme reply, released after a newer choice has settled, changes nothing', async () => {
  const { choose, seen, release, settle } = await themeWindow(['dark']);
  choose('dark');
  await settle();
  choose('light');
  await settle();
  const shown = { drawn: 'light', stored: 'light', core: 'light' };
  assert.deepEqual(await seen(), shown, 'the newer choice is shown');
  release('dark');
  await settle();
  assert.deepEqual(await seen(), shown, 'the older reply, released late, changes nothing');
});

test('an older theme reply, released after a newer status push alone, changes nothing', async () => {
  const { core, choose, seen, release, settle } = await themeWindow(['dark']);
  choose('dark');
  await settle();
  await core.call('settings.set', { values: { appearance: 'light' } });
  await settle();
  const shown = { drawn: 'light', stored: 'light', core: 'light' };
  assert.deepEqual(await seen(), shown, 'the newer push is shown');
  release('dark');
  await settle();
  assert.deepEqual(await seen(), shown, 'the older reply, released late, changes nothing');
});

test('two theme replies landing in reverse order, with the pushes held, leave the core\'s theme', async () => {
  const { choose, seen, release, settle, pushes } = await themeWindow(['dark', 'light']);
  pushes.hold = true;
  choose('dark');
  choose('light');
  await settle();
  release('light');
  await settle();
  release('dark');
  await settle();
  const shown = { drawn: 'light', stored: 'light', core: 'light' };
  assert.deepEqual(await seen(), shown, 'the older reply, landing last, does not draw its theme');
  pushes.hold = false;
  for (const deliver of pushes.kept.splice(0)) deliver();
  await settle();
  assert.deepEqual(await seen(), shown, 'the held pushes, in order, end on the core\'s theme');
});

test('the language the core last set is kept, so a window opened after the core stopped still speaks it', async () => {
  const first = await start({ core: { settings: { language: 'es' } } });
  assert.equal(first.stored['escuchito-language'], 'es', 'kept from the core\'s settings');
  const later = await start({ core: { state: ['core-stopped'] }, stored: { 'escuchito-language': first.stored['escuchito-language'] } });
  assert.equal(later.doc.documentElement.getAttribute('lang'), 'es');
  assert.equal(later.doc.querySelector('.banner-title').textContent, es.coreStoppedTitle);
  const fresh = await start({ core: { state: ['core-stopped'] } });
  assert.equal(fresh.doc.documentElement.getAttribute('lang'), 'en', 'nothing kept: English, never the system\'s language');
});

test('a bridge that cannot listen still asks the core and shows what it says', async () => {
  const doc = createDocument();
  const host = doc.createElement('div');
  host.id = 'app';
  doc.body.append(host);
  const timers = [];
  const core = createFakeCore({ state: ['no-model'], schedule: fn => timers.push(fn) });
  const env = {
    document: doc, console: { warn() {}, error() {} }, location: { hash: '', search: '' }, addEventListener() {}, removeEventListener() {},
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }), localStorage: { getItem: () => null, setItem() {} },
    getComputedStyle: () => ({ getPropertyValue: () => '' }), setTimeout() {}, clearTimeout() {}, setInterval() {}, clearInterval() {},
  };
  installFakeTauri(env, core);
  env.__TAURI__.event.listen = async () => { throw new Error('events are not allowed here'); };
  startShell(env, { features: FEATURES, dictionaries: strictDictionaries(DICTIONARIES) });
  for (let round = 0; round < 12; round += 1) { while (timers.length) timers.shift()(); await new Promise(done => setImmediate(done)); }
  assert.deepEqual([...doc.querySelectorAll('.banner')].map(banner => banner.dataset.state), ['no-model']);
});
