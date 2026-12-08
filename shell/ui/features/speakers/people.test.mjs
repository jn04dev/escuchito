import test from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, keydown } from '../../testing/fake-dom.js';
import { startSpeakers, text } from './speakers-harness.mjs';

const slot = doc => doc.querySelector('[data-slot="people"]');
const people = doc => [...slot(doc).querySelectorAll('.person')];
const named = doc => people(doc).map(one => text(one.querySelector('.person-name')));
const personOf = (doc, name) => people(doc).find(one => text(one.querySelector('.person-name')) === name);
function choose(doc, person, id) {
  person.querySelector('.person-actions').click();
  const entry = doc.querySelector(`.popover [data-id="${id}"]`);
  assert.ok(entry, `the menu offers ${id}`);
  entry.click();
}
async function typeAndSave(input, value, settle) {
  input.value = value;
  input.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  keydown(input, 'Enter');
  await settle();
}

test('People lists each person with the recordings they speak in and their saved voices (SPK-8)', async () => {
  const { doc } = await startSpeakers();
  assert.equal(text(slot(doc).querySelector('.speakers-heading')), 'People');
  assert.deepEqual(named(doc), ['Ana Prueba', 'Leo Ejemplo', 'Mara Muestra', 'Teo Ensayo']);
  assert.deepEqual(people(doc).map(one => text(one.querySelector('.person-count'))), ['In 2 recordings', 'In 2 recordings', 'In 1 recording', 'In 2 recordings']);
  assert.deepEqual(people(doc).map(one => text(one.querySelector('.person-voices'))), ['1 saved voice', '1 saved voice', '1 saved voice', '']);
});

test('Rename changes the person\'s name wherever they speak (SPK-8)', async () => {
  const { doc, core, settle } = await startSpeakers();
  choose(doc, personOf(doc, 'Ana Prueba'), 'rename');
  const input = slot(doc).querySelector('.name-field input');
  assert.equal(input.value, 'Ana Prueba');
  assert.equal(slot(doc).querySelectorAll('.name-options [role="option"]').length, 0, 'no known names offered for a rename');
  await typeAndSave(input, 'Ana Nueva', settle);
  assert.deepEqual(named(doc), ['Ana Nueva', 'Leo Ejemplo', 'Mara Muestra', 'Teo Ensayo']);
  assert.equal((await core.call('library.recording', { id: 101 })).speakers[0].name, 'Ana Nueva');
});

test('a name another person has is refused in the field, in the window\'s words, before the core is asked', async () => {
  const { doc, core, settle } = await startSpeakers();
  choose(doc, personOf(doc, 'Ana Prueba'), 'rename');
  const input = slot(doc).querySelector('.name-field input');
  await typeAndSave(input, '  leo   EJEMPLO ', settle);
  assert.equal(text(slot(doc).querySelector('.name-field .field-error')), 'Another person already has that name.');
  assert.equal(doc.querySelector('.toast-error') === null, true)
  assert.deepEqual((await core.call('people.list')).people.map(p => p.name), ['Ana Prueba', 'Leo Ejemplo', 'Mara Muestra', 'Teo Ensayo']);
});

test('Delete asks first; then their saved voices go and their speakers are numbered again (SPK-8, SAT-29)', async () => {
  const { doc, core, settle, openRow } = await startSpeakers();
  const { host } = await openRow(101);
  choose(doc, personOf(doc, 'Ana Prueba'), 'delete');
  const sheet = doc.querySelector('.sheet');
  assert.equal(text(sheet.querySelector('.sheet-title')), 'Delete Ana Prueba?');
  assert.equal(text(sheet.querySelector('.sheet-body')), 'Every speaker named Ana Prueba becomes numbered again. Their saved voice is deleted too. This can’t be undone.');
  sheet.querySelector('[data-action="cancel"]').click();
  await settle();
  assert.deepEqual(named(doc), ['Ana Prueba', 'Leo Ejemplo', 'Mara Muestra', 'Teo Ensayo'], 'Cancel deletes nobody');
  choose(doc, personOf(doc, 'Ana Prueba'), 'delete');
  doc.querySelector('.sheet [data-action="delete"]').click();
  await settle();
  assert.deepEqual(named(doc), ['Leo Ejemplo', 'Mara Muestra', 'Teo Ensayo']);
  assert.equal(text(host.querySelector('.speaker-chip[data-label="1"] .speaker-name')), 'Speaker 1');
  assert.ok(!(await core.call('people.list')).people.some(p => p.name === 'Ana Prueba'));
  assert.equal(text(doc.querySelector('.toast .toast-text')), 'Ana Prueba deleted.');
});

test('deleting a person ends the speaker Undo, as the core does', async () => {
  const { doc, core, settle, openRow } = await startSpeakers();
  const { host } = await openRow(101);
  host.querySelector('.speaker-chip[data-label="2"] .speaker-actions').click();
  doc.querySelector('.popover [data-id="unname"]').click();
  await settle();
  assert.ok(host.querySelector('.speaker-undo'));
  choose(doc, personOf(doc, 'Mara Muestra'), 'delete');
  doc.querySelector('.sheet [data-action="delete"]').click();
  await settle();
  assert.equal(host.querySelector('.speaker-undo') === null, true)
  await assert.rejects(core.call('speakers.undo', { session_id: 101 }), /nothing to undo/);
});

test('a person named in the reader joins People at once', async () => {
  const { doc, settle, openRow } = await startSpeakers();
  const { host } = await openRow(101);
  host.querySelector('.speaker-chip[data-label="3"] .speaker-name').click();
  await typeAndSave(host.querySelector('.name-field input'), 'Nina Nueva', settle);
  assert.deepEqual(named(doc), ['Ana Prueba', 'Leo Ejemplo', 'Mara Muestra', 'Nina Nueva', 'Teo Ensayo']);
  assert.equal(text(personOf(doc, 'Nina Nueva').querySelector('.person-count')), 'In 1 recording');
});

test('with nobody named, People draws nothing, so the home screen hides its place', async () => {
  const { doc } = await startSpeakers({ core: { empty: true } });
  assert.equal(slot(doc).children.length, 0);
});

test('People speaks Spanish', async () => {
  const { doc } = await startSpeakers({ settings: { language: 'es' } });
  assert.equal(text(slot(doc).querySelector('.speakers-heading')), 'Personas');
  assert.deepEqual(people(doc).map(one => text(one.querySelector('.person-count'))).slice(2, 3), ['En 1 grabación']);
  assert.equal(text(people(doc)[0].querySelector('.person-voices')), '1 voz guardada');
});

test('more than twelve people: the first twelve show, and Show all opens the rest', async () => {
  const started = await startSpeakers({ home: false });
  for (let at = 0; at < 11; at += 1) started.core.data.people.push({ id: 50 + at, name: `Zeta Prueba ${String(at).padStart(2, '0')}`, voiceprints: at === 0 ? 3 : 0 });
  const { mountPeople } = await import('./speakers.js');
  const host = started.doc.createElement('div');
  started.doc.body.append(host);
  mountPeople(host, started.app);
  await started.settle();
  assert.equal(host.querySelectorAll('.person').length, 12);
  const all = host.querySelector('.people-all');
  assert.equal(text(all), 'Show all 15');
  all.click();
  assert.equal(host.querySelectorAll('.person').length, 15);
  assert.equal(text(host.querySelector('.people-all')), 'Show fewer');
  assert.equal(text([...host.querySelectorAll('.person')].find(one => /Zeta Prueba 00/.test(text(one))).querySelector('.person-voices')), '3 saved voices');
});

test('a delete the core refuses still ends the window\'s Undo: the core ends its own before it checks the person', async () => {
  const { doc, core, settle, openRow } = await startSpeakers();
  const { host } = await openRow(101);
  host.querySelector('.speaker-chip[data-label="2"] .speaker-actions').click();
  doc.querySelector('.popover [data-id="unname"]').click();
  await settle();
  choose(doc, personOf(doc, 'Teo Ensayo'), 'delete');
  await core.call('people.delete', { person_id: 4 });
  doc.querySelector('.sheet [data-action="delete"]').click();
  await settle();
  assert.match(text(doc.querySelector('.toast-error')), /no longer exists/);
  assert.equal(host.querySelector('.speaker-undo') === null, true)
});
