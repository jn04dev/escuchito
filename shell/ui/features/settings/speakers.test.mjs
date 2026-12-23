// Speakers (UI-13; SPK-8, SPK-9, SPK-14's threshold, SPK-16): the suggestion switch with its plain
// words, the clustering threshold, the people with rename and delete, and "Delete all saved
// voices" with a confirm.
import test from 'node:test';
import assert from 'node:assert/strict';
import * as settings from './settings.js';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { FakeEvent, keydown } from '../../testing/fake-dom.js';
import { lastUndo, speakerEdit } from '../speakers/session.js';

const words = node => node?.textContent.replace(/\s+/g, ' ').trim() ?? null;
const open = (options = {}) => startInFakeWindow({ hash: '#/settings/speakers', overrides: { settings }, ...options });
const status = (doc, key) => doc.querySelector(`[data-setting="${key}"] .setting-status`);
const sheet = doc => doc.querySelector('.sheet');
const person = (doc, name) => [...doc.querySelectorAll('.person')].find(node => words(node.querySelector('.person-name')) === name);
function set(control, value) {
  control.focus();
  if (control.type === 'checkbox') control.checked = value;
  else control.value = value;
  control.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  control.dispatchEvent(new FakeEvent('change', { bubbles: true }));
}

test('the suggestion switch is off by default and says in plain words what turning it on does (SPK-9)', async () => {
  const { doc } = await open();
  const toggle = doc.querySelector('#settings-suggest-names');
  assert.equal(toggle.type, 'checkbox');
  assert.equal(toggle.checked, false);
  assert.equal(words(doc.querySelector('label[for="settings-suggest-names"]')), 'Suggest names for voices I have named');
  const help = words(doc.querySelector('[data-setting="suggest_names"] .setting-help'));
  assert.match(help, /stores a voiceprint of each person you name, on this Mac only/);
  assert.match(help, /stay, with this switch on or off, until you remove them/);
  assert.match(help, /delete the person, remove or change the name you gave, or use Delete all saved voices/);
  assert.match(help, /people you have already named, from recordings whose audio is still kept/);
});

test('turning the switch on saves at once', async () => {
  const { doc, core, settle } = await open();
  set(doc.querySelector('#settings-suggest-names'), true);
  await settle();
  assert.equal(core.settings().suggest_names, true);
  assert.equal(words(status(doc, 'suggest_names')), 'Saved');
});

test('the threshold shows 0.80 by default, says what it does, and a new value saves at once (SPK-14, SPK-T)', async () => {
  const { doc, core, settle } = await open();
  const slider = doc.querySelector('#settings-speaker-threshold');
  assert.equal(slider.type, 'range');
  assert.deepEqual([slider.getAttribute('min'), slider.getAttribute('max'), slider.getAttribute('step')], ['0.7', '1.1', '0.01']);
  assert.equal(slider.value, '0.8');
  assert.equal(words(doc.querySelector('.threshold-value')), '0.80');
  const help = words(doc.querySelector('[data-setting="speaker_threshold"] .setting-help'));
  assert.match(help, /lower value keeps similar voices apart/);
  assert.match(help, /higher value joins them/);
  assert.match(help, /next recording labelled; recordings already labelled do not change/);
  assert.equal(doc.querySelector('[data-action="threshold-reset"]').disabled, true);
  set(slider, '0.9');
  await settle();
  assert.equal(core.settings().speaker_threshold, 0.9);
  assert.equal(words(doc.querySelector('.threshold-value')), '0.90');
  assert.equal(words(status(doc, 'speaker_threshold')), 'Saved');
  doc.querySelector('[data-action="threshold-reset"]').click();
  await settle();
  assert.equal(core.settings().speaker_threshold, 0.8);
});

test('the section speaks the page\'s language, and shows the threshold the core holds', async () => {
  const { doc } = await open({ core: { settings: { language: 'es', speaker_threshold: 0.95 } } });
  assert.equal(words(doc.querySelector('label[for="settings-speaker-threshold"]')), 'Facilidad para unir voces');
  assert.equal(words(doc.querySelector('.threshold-value')), '0.95');
  assert.equal(doc.querySelector('[data-action="threshold-reset"]').disabled, false);
});

test('People lists each person with their recordings and saved voices (SPK-8)', async () => {
  const { doc } = await open();
  assert.deepEqual([...doc.querySelectorAll('.person-name')].map(words), ['Ana Prueba', 'Leo Ejemplo', 'Mara Muestra', 'Teo Ensayo']);
  assert.match(words(person(doc, 'Teo Ensayo')), /no saved voice/);
  assert.match(words(person(doc, 'Ana Prueba')), /1 saved voice/);
  assert.match(words(person(doc, 'Ana Prueba')), /recording/);
});

test('People says how well each voice is known while names are suggested, and nothing otherwise', async () => {
  const levels = { 'Ana Prueba': 1, 'Leo Ejemplo': 4, 'Mara Muestra': 12, 'Teo Ensayo': 0 };
  const wrap = inner => ({ ...inner, call: async (method, params) => {
    const answer = await inner.call(method, params);
    if (method !== 'people.list') return answer;
    return { ...answer, people: answer.people.map(p => {
      const n = levels[p.name];
      return { ...p, voiceprints: n, maturity: n >= 10 ? 'mature' : n >= 3 ? 'growing' : n ? 'new' : null, profile_recordings: n || null };
    }) };
  } });
  const { doc } = await open({ wrap });
  assert.match(words(person(doc, 'Ana Prueba')), /New voice: named by itself from 3 recordings/);
  assert.match(words(person(doc, 'Leo Ejemplo')), /Growing voice: 4 recordings, mature at 10/);
  assert.match(words(person(doc, 'Mara Muestra')), /Mature voice: 12 recordings/);
  assert.equal(person(doc, 'Teo Ensayo').querySelector('[data-maturity]'), null);
  const off = await open({ core: { settings: { suggest_names: false } } });
  assert.equal(off.doc.querySelector('[data-maturity]'), null);
});

test('Rename asks for the new name and renames the person; a name taken is refused in the sheet (SPK-8)', async () => {
  const { doc, core, settle } = await open();
  person(doc, 'Leo Ejemplo').querySelector('[data-action="person-rename"]').click();
  await settle();
  const field = sheet(doc).querySelector('input');
  assert.equal(field.value, 'Leo Ejemplo');
  assert.ok(doc.activeElement === field, 'focus is in the name field');
  field.value = 'Ana Prueba';
  sheet(doc).querySelector('[data-action="save"]').click();
  await settle();
  assert.ok(sheet(doc), 'the sheet stays open');
  assert.match(words(sheet(doc).querySelector('.sheet-error')), /already has that name/);
  field.value = 'Leo Nuevo';
  keydown(field, 'Enter');
  await settle();
  assert.equal(sheet(doc) === null, true);
  assert.ok(person(doc, 'Leo Nuevo'));
  assert.equal((await core.call('people.list')).people.find(p => p.id === 2).name, 'Leo Nuevo');
});

test('Delete asks first, says what goes, then deletes the person and their voices (SPK-8, SPK-16)', async () => {
  const { doc, core, settle } = await open();
  person(doc, 'Ana Prueba').querySelector('[data-action="person-delete"]').click();
  await settle();
  const asked = words(sheet(doc));
  assert.match(asked, /Delete Ana Prueba\?/);
  assert.match(asked, /saved voices are deleted/);
  assert.match(asked, /numbered again/);
  assert.match(asked, /recordings and transcripts stay/);
  sheet(doc).querySelector('[data-action="cancel"]').click();
  await settle();
  assert.ok(person(doc, 'Ana Prueba'));
  person(doc, 'Ana Prueba').querySelector('[data-action="person-delete"]').click();
  await settle();
  sheet(doc).querySelector('[data-action="delete"]').click();
  await settle();
  assert.equal(person(doc, 'Ana Prueba') === undefined, true);
  assert.equal((await core.call('people.list')).people.some(p => p.name === 'Ana Prueba'), false);
  assert.ok([...doc.querySelectorAll('.toast')].some(toast => /Ana Prueba is deleted/.test(words(toast))));
});

test('Delete all saved voices asks first, deletes every voiceprint, keeps the people, and is then off (SPK-16)', async () => {
  const { doc, core, settle } = await open();
  const button = doc.querySelector('[data-action="delete-voiceprints"]');
  assert.match(words(doc.querySelector('[data-setting="voiceprints"]')), /3 saved voices/);
  button.click();
  await settle();
  assert.match(words(sheet(doc)), /Delete all 3 saved voices\?/);
  assert.match(words(sheet(doc)), /people and their names stay/);
  sheet(doc).querySelector('[data-action="delete"]').click();
  await settle();
  assert.deepEqual((await core.call('people.list')).people.map(p => p.voiceprints), [0, 0, 0, 0]);
  assert.equal(doc.querySelectorAll('.person').length, 4);
  assert.ok([...doc.querySelectorAll('.toast')].some(toast => /Deleted 3 saved voices/.test(words(toast))));
  assert.equal(doc.querySelector('[data-action="delete-voiceprints"]').disabled, true);
  assert.match(words(doc.querySelector('[data-setting="voiceprints"]')), /No voices are saved/);
});

test('voices saved without a name are counted and can be deleted with no person named at all (SPK-16)', async () => {
  const { doc, core, settle } = await open({ core: { empty: true, unnamedVoices: 5 } });
  const row = doc.querySelector('[data-setting="voiceprints"]');
  const button = doc.querySelector('[data-action="delete-voiceprints"]');
  assert.equal(doc.querySelectorAll('.person').length, 0);
  assert.match(words(row), /5 saved voices/);
  assert.equal(button.disabled, false);
  button.click();
  await settle();
  assert.match(words(sheet(doc)), /Delete all 5 saved voices\?/);
  sheet(doc).querySelector('[data-action="delete"]').click();
  await settle();
  assert.equal((await core.call('people.list')).saved_voices, 0);
  assert.ok([...doc.querySelectorAll('.toast')].some(toast => /Deleted 5 saved voices/.test(words(toast))));
  assert.match(words(row), /No voices are saved/);
  assert.equal(button.disabled, true);
});

test('saved voices with a name and without are counted together, and one alone reads as one', async () => {
  const both = await open({ core: { unnamedVoices: 2 } });
  assert.match(words(both.doc.querySelector('[data-setting="voiceprints"]')), /5 saved voices/);
  const { doc, settle } = await open({ core: { empty: true, unnamedVoices: 1 } });
  assert.match(words(doc.querySelector('[data-setting="voiceprints"]')), /1 saved voice,/);
  doc.querySelector('[data-action="delete-voiceprints"]').click();
  await settle();
  assert.match(words(sheet(doc)), /Delete the 1 saved voice\?/);
});

// The core ends every speaker Undo when it takes "Delete all saved voices", and keeps it when it
// refuses (speakers.js, "FOR SETTINGS"): the window's Undo follows it.
async function deleteAllVoices(doc, settle) {
  doc.querySelector('[data-action="delete-voiceprints"]').click();
  await settle();
  sheet(doc).querySelector('[data-action="delete"]').click();
  await settle();
}

test('Delete all saved voices ends the window\'s speaker Undo (SPK-7, SPK-16)', async () => {
  const { doc, settle, app } = await open();
  await speakerEdit(app, 'speakers.unname', { speaker_id: 1012 });
  assert.deepEqual(lastUndo(app), { session_id: 101, kind: 'unname' }, 'an Undo is held');
  await deleteAllVoices(doc, settle);
  assert.equal(lastUndo(app), null);
});

test('a refused Delete all saved voices leaves the window\'s speaker Undo held', async () => {
  const refusing = inner => ({ ...inner, call: (method, params) => (method === 'people.delete_voiceprints'
    ? Promise.reject(new Error('Refused: the voices could not be deleted')) : inner.call(method, params)) });
  const { doc, settle, app } = await open({ wrap: refusing });
  await speakerEdit(app, 'speakers.unname', { speaker_id: 1012 });
  await deleteAllVoices(doc, settle);
  assert.ok([...doc.querySelectorAll('.toast')].some(toast => /could not be deleted/.test(words(toast))), 'the refusal is shown');
  assert.deepEqual(lastUndo(app), { session_id: 101, kind: 'unname' });
});

// The core ends every speaker Undo before it checks the person (`people.delete`), so the
// window's ends whether the delete is taken or refused (speakers.js, "FOR SETTINGS").
async function confirmDelete(doc, settle, name) {
  person(doc, name).querySelector('[data-action="person-delete"]').click();
  await settle();
  sheet(doc).querySelector('[data-action="delete"]').click();
  await settle();
}

test('Delete on a person ends the window\'s speaker Undo (SPK-7, SPK-8)', async () => {
  const { doc, settle, app } = await open();
  await speakerEdit(app, 'speakers.unname', { speaker_id: 1012 });
  assert.deepEqual(lastUndo(app), { session_id: 101, kind: 'unname' }, 'an Undo is held');
  await confirmDelete(doc, settle, 'Teo Ensayo');
  assert.equal(person(doc, 'Teo Ensayo'), undefined, 'the delete is taken');
  assert.equal(lastUndo(app), null);
});

// The sheet is open on a person another window has deleted since, and an edit is made after.
async function refusedDelete() {
  const opened = await open();
  const { doc, core, settle, app } = opened;
  person(doc, 'Teo Ensayo').querySelector('[data-action="person-delete"]').click();
  await settle();
  await core.call('people.delete', { person_id: 4 });
  await speakerEdit(app, 'speakers.unname', { speaker_id: 1012 });
  assert.deepEqual(lastUndo(app), { session_id: 101, kind: 'unname' }, 'an Undo is held');
  sheet(doc).querySelector('[data-action="delete"]').click();
  await settle();
  assert.ok([...doc.querySelectorAll('.toast')].some(toast => /no longer exists/.test(words(toast))), 'the refusal is shown');
  return opened;
}

test('a Delete on a person the core refuses ends the window\'s speaker Undo all the same', async () => {
  const { app } = await refusedDelete();
  assert.equal(lastUndo(app), null);
});

test('the fake core, as the core, ends its speaker Undo before it checks the person to delete', async () => {
  const { core } = await refusedDelete();
  await assert.rejects(core.call('speakers.undo', { session_id: 101 }), /nothing to undo in recording 101/);
});

test('with no people yet, the list says how one is added', async () => {
  const { doc } = await open({ core: { empty: true } });
  assert.equal(doc.querySelectorAll('.person').length, 0);
  assert.match(words(doc.querySelector('.people-empty')), /Name a speaker in a recording/);
});

test('the people are asked again when the library changes', async () => {
  const { doc, settle, app } = await open();
  await app.call('people.rename', { person_id: 4, name: 'Teo Cambio' });
  await settle();
  assert.ok(person(doc, 'Teo Cambio'));
});

test('auto-match is off by default, waits for suggestions, says how sure it must be, and saves at once (v1.3)', async () => {
  const { doc, core, settle } = await open();
  const toggle = doc.querySelector('#settings-auto-approve');
  assert.equal(toggle.type, 'checkbox');
  assert.equal(toggle.checked, false);
  assert.equal(toggle.disabled, true, 'it acts only while Suggest names is on');
  assert.equal(words(doc.querySelector('label[for="settings-auto-approve"]')), 'Auto-match voices I know well');
  const help = words(doc.querySelector('[data-setting="auto_approve_speakers"] .setting-help'));
  assert.match(help, /at least three recordings/);
  assert.match(help, /Auto-matched with Undo/);
  assert.match(help, /never added to the person's saved voice unless you choose Keep/);
  set(doc.querySelector('#settings-suggest-names'), true);
  await settle();
  assert.equal(doc.querySelector('#settings-auto-approve').disabled, false);
  set(doc.querySelector('#settings-auto-approve'), true);
  await settle();
  assert.equal(core.settings().auto_approve_speakers, true);
  assert.equal(words(status(doc, 'auto_approve_speakers')), 'Saved');
});
