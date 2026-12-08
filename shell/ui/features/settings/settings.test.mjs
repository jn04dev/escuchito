// The Settings page (UI-13): its sections, the way between them, Back and Esc, and its words
// in the core's language. Run through the shell in a fake window over the fake core.
import test from 'node:test';
import assert from 'node:assert/strict';
import * as settings from './settings.js';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { keydown } from '../../testing/fake-dom.js';

const open = (hash, options = {}) => startInFakeWindow({ hash, overrides: { settings }, ...options });
const words = node => node?.textContent.replace(/\s+/g, ' ').trim() ?? null;
const links = doc => [...doc.querySelectorAll('.settings-nav a')];

test('Settings lists its eight sections, in order, and opens the first when none is named (UI-13)', async () => {
  const { doc } = await open('#/settings');
  assert.deepEqual(links(doc).map(words), ['General', 'Day parts', 'Transcription', 'Audio', 'Speakers', 'Pendant', 'Files', 'Licences']);
  assert.deepEqual(links(doc).map(a => a.getAttribute('href')), settings.SECTIONS.map(id => `#/settings/${id}`));
  assert.equal(doc.querySelector('.settings-nav [aria-current="page"]').getAttribute('href'), '#/settings/general');
  assert.equal(words(doc.querySelector('.settings-section h2')), 'General');
  assert.equal(words(doc.querySelector('.settings h1')), 'Settings');
});

test('a section named in the route opens; a name that is not a section opens the first', async () => {
  const speakers = await open('#/settings/speakers');
  assert.equal(words(speakers.doc.querySelector('.settings-section h2')), 'Speakers');
  assert.equal(speakers.doc.querySelector('.settings-nav [aria-current="page"]').getAttribute('href'), '#/settings/speakers');
  const other = await open('#/settings/nothing-here');
  assert.equal(words(other.doc.querySelector('.settings-section h2')), 'General');
});

test('a section link opens its section and keeps focus on the link it pressed', async () => {
  const { doc, app, settle } = await open('#/settings/general');
  const audio = links(doc).find(a => a.getAttribute('href') === '#/settings/audio');
  audio.click();
  await settle();
  assert.deepEqual(app.router.current(), { name: 'settings', section: 'audio' });
  assert.equal(words(doc.querySelector('.settings-section h2')), 'Audio');
  assert.equal(doc.activeElement.getAttribute('href'), '#/settings/audio');
});

test('Back and Esc leave Settings for the home', async () => {
  const { doc, app, settle } = await open('#/settings/general');
  doc.querySelector('[data-action="settings-back"]').click();
  await settle();
  assert.equal(app.router.current().name, 'home');

  app.router.navigate({ name: 'settings', section: 'audio' });
  await settle();
  const heading = doc.querySelector('.settings-nav a');
  heading.focus();
  assert.equal(keydown(heading, 'Escape').defaultPrevented, true);
  await settle();
  assert.equal(app.router.current().name, 'home');
});

test('the page speaks the core\'s language, and changes with it while open (UI-14)', async () => {
  const { doc, core, app, settle } = await open('#/settings/general', { core: { settings: { language: 'es' } } });
  assert.deepEqual(links(doc).map(words), ['General', 'Partes del día', 'Transcripción', 'Audio', 'Hablantes', 'Colgante', 'Archivos', 'Licencias']);
  assert.equal(words(doc.querySelector('.settings h1')), 'Ajustes');
  await app.call('settings.set', { values: { language: 'en' } });
  await settle();
  assert.equal(core.settings().language, 'en');
  assert.equal(words(doc.querySelector('.settings h1')), 'Settings');
  assert.equal(words(doc.querySelector('.settings-section h2')), 'General');
});

test('leaving Settings unmounts the page and stops it listening', async () => {
  const { doc, app, settle } = await open('#/settings/general');
  app.router.navigate({ name: 'home' });
  await settle();
  assert.equal(doc.querySelector('.settings') === null, true);
  await app.call('settings.set', { values: { language: 'es' } });
  await settle();
  assert.equal(doc.querySelector('.settings') === null, true);
});
