import test from 'node:test';
import assert from 'node:assert/strict';
import { keydown } from '../../testing/fake-dom.js';
import { startInFakeWindow as start } from '../../testing/shell-window.js';
import en from '../../i18n/shell.en.js';

test('the window has the layout of UI-1, and every feature is mounted in its place', async () => {
  const { doc, mounted, root } = await start();
  assert.ok(root.querySelector('aside.sidebar .wordmark'));
  assert.equal(doc.querySelector('.wordmark').textContent, 'escuchito');
  const input = doc.querySelector('.topbar [data-slot="search"] input[data-search-input]');
  assert.equal(input.getAttribute('type'), 'search');
  assert.equal(input.getAttribute('aria-label'), en.search);
  assert.equal(doc.querySelector('[data-action="theme"]').getAttribute('aria-label'), en.appearance);
  assert.equal(doc.querySelector('[data-action="more"]').getAttribute('aria-label'), en.more);
  assert.ok(doc.querySelector('.banners[aria-live="polite"]'));
  assert.deepEqual([...doc.querySelectorAll('.main-column > [data-slot]')].map(slot => slot.dataset.slot), ['people', 'voices', 'recent']);
  assert.deepEqual(mounted.map(([fn, slot]) => `${fn}@${slot}`).sort(), [
    'library.mountCalendar@calendar', 'library.mountRecent@recent', 'library.mountSearch@search', 'pendant.mountPendantStatus@pendant',
    'reader.mountReader@reader', 'setup.mountNotice@notice', 'speakers.mountPeople@people', 'speakers.mountVoices@voices']);
});

test('no model installed shows once health answers, and its action opens the model\'s settings (MOD-6)', async () => {
  const { doc, banners, env } = await start({ core: { state: ['no-model'] } });
  assert.deepEqual(banners(), ['no-model']);
  doc.querySelector('[data-state="no-model"] button').click();
  assert.equal(env.location.hash, '#/settings/transcription');
});

test('a model that failed to load shows with the core\'s own detail (deferred row 17)', async () => {
  const { doc, banners } = await start({ core: { state: ['model-failed'] } });
  assert.deepEqual(banners(), ['model-failed']);
  assert.match(doc.querySelector('.banner-detail').textContent, /failed to load/);
});

test('transcription stopped arrives by push, and its restart goes through processes.restart_worker (ENG-12)', async () => {
  const { doc, core, banners, settle } = await start();
  assert.deepEqual(banners(), []);
  core.force('transcription-stopped');
  await settle();
  assert.deepEqual(banners(), ['transcription-stopped']);
  doc.querySelector('[data-state="transcription-stopped"] button').click();
  await settle();
  assert.deepEqual(banners(), []);
  assert.equal((await core.call('status')).transcription_stopped, false);
});

test('the core stopping shows that banner alone, and the pendant feature can read it (W12)', async () => {
  const { doc, core, app, banners, settle } = await start({ core: { state: ['no-model', 'low-disk'] } });
  assert.deepEqual(banners(), ['no-model', 'low-disk']);
  core.force('core-stopped');
  await settle();
  assert.deepEqual(banners(), ['core-stopped']);
  assert.equal(doc.querySelector('.banner').getAttribute('role'), 'alert');
  assert.equal(app.state.coreStopped(), true);
  doc.querySelector('[data-state="core-stopped"] button').click();
  await settle();
  assert.deepEqual(banners(), ['core-stopped'], 'a retry against a stopped core changes nothing');
});

test('a core that was gone before the window started shows as stopped', async () => {
  const { banners } = await start({ core: { state: ['core-stopped'] } });
  assert.deepEqual(banners(), ['core-stopped']);
});

test('a core the shell could not start shows the core-stopped banner from the start, and no refusal toast (W12)', async () => {
  for (const words of ['The bundled transcription core is missing. Reinstall Escuchito.', 'Build the bundled core first, or set ESCUCHITO_DEV_PYTHON for development']) {
    const absent = { call: async () => { throw new Error(words); }, on() {}, onCoreError() {} };
    const { app, doc, banners } = await start({ fakeCore: absent });
    assert.equal(app.state.coreStopped(), true, words);
    assert.deepEqual(banners(), ['core-stopped'], words);
    await assert.rejects(app.call('library.days', { limit: 7 }));
    assert.equal(doc.querySelectorAll('.toast').length, 0, words);
  }
});

test('low disk space shows on the home screen, not on Settings (AUD-8)', async () => {
  const { banners, app, settle } = await start({ core: { state: ['low-disk'] } });
  assert.deepEqual(banners(), ['low-disk']);
  app.router.navigate({ name: 'settings', section: null });
  await settle();
  assert.deepEqual(banners(), []);
});

test('Cmd+F, Cmd+K and / focus the search field', async () => {
  const { doc } = await start();
  const input = doc.querySelector('input[data-search-input]');
  for (const [key, mods] of [['f', { metaKey: true }], ['k', { metaKey: true }], ['/', {}]]) {
    doc.body.focus();
    const event = keydown(doc.body, key, mods);
    assert.equal(doc.activeElement, input, key);
    assert.equal(event.defaultPrevented, true);
  }
});

test('the theme menu sets the appearance through the core\'s settings; Esc closes it', async () => {
  const { doc, settle } = await start();
  const button = doc.querySelector('[data-action="theme"]');
  button.click();
  assert.equal([...doc.querySelectorAll('.menu-item')].map(item => item.textContent).join('|'), [en.themeSystem, en.themeLight, en.themeDark].join('|'));
  keydown(doc.activeElement, 'Escape');
  assert.equal(doc.querySelector('[role="menu"]'), null);
  assert.equal(doc.activeElement, button);
  button.click();
  doc.querySelector('.menu-item[data-id="dark"]').click();
  await settle();
  assert.equal(doc.documentElement.getAttribute('data-theme'), 'dark');
});

test('the three-dots menu opens Settings, Deleted and Health Check as pages in place of the home', async () => {
  const { doc, mounted, root, settle } = await start();
  for (const [id, fn, extra] of [['settings', 'settings.mountSettings', null], ['deleted', 'library.mountDeleted', undefined], ['health', 'setup.mountHealth', undefined]]) {
    doc.querySelector('[data-action="more"]').click();
    doc.querySelector(`.menu-item[data-id="${id}"]`).click();
    await settle();
    assert.equal(root.dataset.route, id);
    const last = mounted.filter(([name]) => !name.startsWith('unmount')).at(-1);
    assert.deepEqual([last[0], last[1], last[2]], [fn, 'page', extra]);
  }
  assert.ok(mounted.some(([name]) => name === 'unmount settings.mountSettings'));
  assert.equal(doc.querySelector('.main-column').hidden, true);
});

test('the reader opens over the home on its route, and the keys fall back to it there', async () => {
  const { app, root, settle, doc } = await start();
  const heard = [];
  app.keys.register('reader', doc.querySelector('[data-slot="reader"]'), key => { heard.push(`reader:${key}`); return true; });
  app.keys.register('library', doc.querySelector('[data-slot="recent"]'), key => { heard.push(`library:${key}`); return true; });
  keydown(doc.body, 'ArrowDown');
  app.router.navigate({ name: 'reader', id: 101, line: null });
  await settle();
  assert.equal(root.hasAttribute('data-reader-open'), true);
  assert.equal(doc.querySelector('.reader-layer').getAttribute('aria-hidden'), 'false');
  keydown(doc.body, ' ');
  app.router.navigate({ name: 'home' });
  await settle();
  assert.equal(root.hasAttribute('data-reader-open'), false);
  assert.deepEqual(heard, ['library:down', 'reader:space']);
});

// A key as the browser handles it: the keydown, then, unless it was prevented, the native
// action of a focused button (Enter and Space press it). The fake DOM has no native actions.
function press(target, key) {
  const event = keydown(target, key);
  if (!event.defaultPrevented && (key === 'Enter' || key === ' ') && target.localName === 'button') target.click();
  return event;
}

test('on Settings and Health Check, Up, Down, Enter and Space reach no hidden feature, and a page button does its own action', async () => {
  const pressed = [];
  const pageButton = name => host => {
    const button = host.ownerDocument.createElement('button');
    button.dataset.page = name;
    button.addEventListener('click', () => pressed.push(name));
    host.append(button);
    return { unmount() {} };
  };
  const { app, doc, settle } = await start({ overrides: { settings: { mountSettings: pageButton('settings') }, setup: { mountHealth: pageButton('health') } } });
  const heard = [];
  app.keys.register('library', doc.querySelector('[data-slot="recent"]'), key => { heard.push(`library:${key}`); return true; });
  for (const route of [{ name: 'settings', section: null }, { name: 'health' }]) {
    app.router.navigate(route);
    await settle();
    const button = doc.querySelector(`[data-page="${route.name}"]`);
    button.focus();
    for (const key of ['ArrowUp', 'ArrowDown', 'Enter', ' ']) {
      assert.equal(press(button, key).defaultPrevented, false, `${route.name} button ${key}`);
      assert.equal(press(doc.body, key).defaultPrevented, false, `${route.name} body ${key}`);
    }
  }
  assert.deepEqual(heard, []);
  assert.deepEqual(pressed, ['settings', 'settings', 'health', 'health']);
});

test('Enter on the top bar\'s theme button opens its menu, and Down on the home still reaches the library', async () => {
  const { app, doc } = await start();
  const heard = [];
  app.keys.register('library', doc.querySelector('[data-slot="recent"]'), key => { heard.push(`library:${key}`); return true; });
  assert.equal(press(doc.body, 'ArrowDown').defaultPrevented, true);
  const themeButton = doc.querySelector('[data-action="theme"]');
  themeButton.focus();
  assert.equal(press(themeButton, 'Enter').defaultPrevented, false);
  assert.ok(doc.querySelector('[role="menu"]'), 'the theme menu is open');
  assert.deepEqual(heard, ['library:down']);
});

test('while a sheet or a menu is open, Up, Down, Enter and Space reach no feature behind it', async () => {
  const { app, doc } = await start();
  const heard = [];
  app.keys.register('library', doc.querySelector('[data-slot="recent"]'), key => { heard.push(`library:${key}`); return true; });
  app.keys.register('reader', doc.querySelector('[data-slot="reader"]'), key => { heard.push(`reader:${key}`); return true; });
  const sheet = app.sheet({ title: 'Sheet', body: 'Body', actions: [{ id: 'cancel', label: 'Cancel' }, { id: 'ok', label: 'OK' }] });
  const cancel = doc.activeElement;
  assert.equal(cancel.dataset.action, 'cancel');
  for (const key of ['ArrowUp', 'ArrowDown', 'Enter', ' ']) assert.equal(keydown(cancel, key).defaultPrevented, false, `sheet ${key}`);
  keydown(cancel, 'f', { metaKey: true });
  assert.equal(doc.activeElement, cancel, 'Cmd+F leaves focus in the sheet');
  keydown(cancel, 'Escape');
  assert.equal(sheet.isOpen(), false);
  doc.querySelector('[data-action="theme"]').click();
  const first = doc.activeElement;
  assert.ok(first.closest('[role="menu"]'));
  for (const key of ['Enter', ' ']) assert.equal(keydown(first, key).defaultPrevented, false, `menu ${key}`);
  keydown(first, 'ArrowDown');
  assert.ok(doc.activeElement.closest('[role="menu"]') && doc.activeElement !== first, 'the menu moves through its own entries');
  keydown(doc.activeElement, 'ArrowUp');
  assert.equal(doc.activeElement, first);
  assert.deepEqual(heard, []);
  keydown(first, 'Escape');
  assert.equal(doc.querySelector('[role="menu"]'), null);
  keydown(doc.body, 'ArrowDown');
  assert.deepEqual(heard, ['library:down'], 'with the layers closed the keys reach the feature again');
});

test('a refusal of the core is an error toast with its words (W33), and so is a failed command', async () => {
  const { app, doc, core, settle } = await start({ core: { state: ['recording'] } });
  await assert.rejects(app.call('device.claim'));
  const toast = doc.querySelector('.toast-error .toast-text');
  assert.equal(toast.textContent, en.coreRefused.replace('{message}', 'stop capture before claiming a device'));
  core.on('command_result', () => {});
  app.events.emit('command_result', { id: 7, result: 'failed: not_connected' });
  await settle();
  assert.equal(doc.querySelectorAll('.toast-error').length, 2);
});

test('while first-run setup is needed, the setup page shows in place of the home', async () => {
  const { mounted, root } = await start({ overrides: { setup: { needsSetup: settings => settings.onboarding_complete === false } }, core: { state: ['onboarding'] } });
  assert.equal(root.dataset.route, 'setup');
  assert.ok(mounted.some(([fn, slot]) => fn === 'setup.mountSetup' && slot === 'page'));
});

test('the low-disk warning follows the page shown: not over first-run setup, on the home once setup is done (AUD-8)', async () => {
  const { core, root, banners, settle } = await start({ overrides: { setup: { needsSetup: settings => settings.onboarding_complete === false } }, core: { state: ['onboarding', 'low-disk'] } });
  assert.equal(root.dataset.route, 'setup');
  assert.deepEqual(banners(), [], 'setup shows, though the router still says home');
  await core.call('settings.set', { values: { onboarding_complete: true } });
  await settle();
  assert.deepEqual([root.dataset.route, banners()], ['home', ['low-disk']]);
});

test('health and storage are asked again each minute and after a model download', async () => {
  const { intervals, core, banners, settle } = await start({ core: { state: ['no-model'] } });
  assert.deepEqual(intervals.map(({ ms }) => ms), [60_000]);
  assert.deepEqual(banners(), ['no-model']);
  await core.call('models.download', { id: 'parakeet-ultra-Q8_0' });
  await settle();
  assert.deepEqual(banners(), []);
  core.force('model-failed');
  intervals[0].fn();
  await settle();
  assert.deepEqual(banners(), ['model-failed']);
});


test('an older health reply, landing after a newer one, does not bring back what the newer cleared', async () => {
  // Start-up, the minute's ask and a model job's end can each ask health and storage; the
  // replies land in any order. Hold the start-up health reply until a download has installed.
  let held = null;
  const wrap = core => ({
    ...core,
    call(method, params) {
      if (method !== 'health' || held) return core.call(method, params);
      const reply = core.call(method, params);
      return new Promise(done => { held = () => done(reply); });
    },
  });
  const { core, banners, settle } = await start({ wrap, core: { state: ['no-model'] } });
  assert.ok(held, 'the start-up health reply is held');
  await core.call('models.download', { id: 'parakeet-ultra-Q8_0' });
  await settle();
  assert.deepEqual(banners(), [], 'the download\'s end asked again: the model is installed');
  held();
  await settle();
  assert.deepEqual(banners(), [], 'the older reply, landing late, changes nothing');
});
