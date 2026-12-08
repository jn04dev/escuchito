import test from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, keydown } from '../../testing/fake-dom.js';
import { startSpeakers, text } from './speakers-harness.mjs';
import { offers } from './name-field.js';

const chipOf = (host, label) => host.querySelector(`.speaker-chip[data-label="${label}"]`);
const names = host => [...host.querySelectorAll('.speaker-chip .speaker-name')].map(text);
function type(input, value) {
  input.value = value;
  input.dispatchEvent(new FakeEvent('input', { bubbles: true }));
}
// Opens a chip's actions menu and chooses one entry.
function choose(doc, chip, id) {
  chip.querySelector('.speaker-actions').click();
  const entry = doc.querySelector(`.popover [data-id="${id}"]`);
  assert.ok(entry, `the menu offers ${id}`);
  entry.click();
}
const spokenBy = async (core, id, speakerId) => (await core.call('library.recording', { id })).rows.filter(row => row.speaker?.id === speakerId);

test('naming a speaker applies the name to every one of its turns at once and creates the person (SPK-6)', async () => {
  const { openRow, core, doc, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  choose(doc, chipOf(host, 3), 'name');
  const input = host.querySelector('.name-field input');
  assert.equal(input.getAttribute('aria-label'), 'Name for Speaker 3');
  assert.equal(doc.activeElement === input, true);
  type(input, '  Nina   Nueva ');
  keydown(input, 'Enter');
  await settle();
  assert.deepEqual(names(host), ['Ana Prueba', 'Leo Ejemplo', 'Nina Nueva']);
  assert.equal(host.querySelector('.name-field') === null, true)
  const turns = await spokenBy(core, 101, 1013);
  assert.ok(turns.length > 0 && turns.every(row => row.speaker.name === 'Nina Nueva'));
  assert.ok((await core.call('people.list')).people.some(p => p.name === 'Nina Nueva'));
});

test('known names are offered as the user types; choosing one names the speaker as that person (SPK-6)', async () => {
  const { openRow, core, doc, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  chipOf(host, 3).querySelector('.speaker-name').click();
  await settle();
  const input = host.querySelector('.name-field input');
  type(input, 'mu');
  assert.deepEqual([...host.querySelectorAll('.name-options [role="option"]')].map(text), ['Mara Muestra']);
  type(input, 'e');
  assert.deepEqual([...host.querySelectorAll('.name-options [role="option"]')].map(text), ['Leo Ejemplo', 'Teo Ensayo'], 'a name starting with the text comes first');
  keydown(input, 'ArrowDown');
  keydown(input, 'ArrowDown');
  assert.equal(input.getAttribute('aria-activedescendant'), host.querySelectorAll('.name-options [role="option"]')[1].id);
  keydown(input, 'Enter');
  await settle();
  assert.deepEqual(names(host), ['Ana Prueba', 'Leo Ejemplo', 'Teo Ensayo']);
  assert.equal((await core.call('people.list')).people.length, 4, 'no new person');
});

test('a typed name that is a known person\'s, in other letters\' case, names that person', async () => {
  const { openRow, core, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(102);
  chipOf(host, 1).querySelector('.speaker-name').click();
  await settle();
  const input = host.querySelector('.name-field input');
  type(input, 'mara MUESTRA');
  host.querySelector('.name-field [data-action="save"]').click();
  await settle();
  assert.equal(names(host)[0], 'Mara Muestra');
  assert.equal((await core.call('people.list')).people.length, 4);
});

test('Esc leaves the name field without naming, and the shell routes no key the field takes', async () => {
  const { openRow, core, doc, settle } = await startSpeakers({ home: false, hash: '#/rec/101' });
  const { host } = await openRow(101);
  choose(doc, chipOf(host, 3), 'name');
  const input = host.querySelector('.name-field input');
  type(input, 'Nadie');
  for (const key of ['ArrowDown', 'ArrowUp']) assert.equal(keydown(input, key).defaultPrevented, true, key);
  const esc = keydown(input, 'Escape');
  assert.equal(esc.defaultPrevented, true, 'taken by the field, so the reader does not close');
  await settle();
  assert.equal(host.querySelector('.name-field') === null, true)
  assert.deepEqual(names(host), ['Ana Prueba', 'Leo Ejemplo', 'Speaker 3']);
  assert.equal(doc.activeElement === chipOf(host, 3).querySelector('.speaker-name'), true, 'focus goes back to the chip');
  assert.equal((await core.call('people.list')).people.length, 4);
});

test('an empty name is not sent: the field says what is missing', async () => {
  const { openRow, core, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  chipOf(host, 3).querySelector('.speaker-name').click();
  await settle();
  const input = host.querySelector('.name-field input');
  type(input, '   ');
  keydown(input, 'Enter');
  await settle();
  assert.equal(text(host.querySelector('.name-field .field-error')), 'Type a name first.');
  assert.equal(input.getAttribute('aria-invalid'), 'true');
  assert.equal((await core.call('library.recording', { id: 101 })).speakers[2].name, null);
});

test('a named speaker\'s name can be changed; the field starts with it (SPK-7)', async () => {
  const { openRow, doc, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  choose(doc, chipOf(host, 1), 'name');
  await settle();
  const input = host.querySelector('.name-field input');
  assert.equal(input.value, 'Ana Prueba');
  assert.equal(input.getAttribute('aria-label'), 'Name for Ana Prueba');
  type(input, 'Ana Otra');
  keydown(input, 'Enter');
  await settle();
  assert.equal(names(host)[0], 'Ana Otra');
});

test('a name is offered when a word of it starts with the text, accents and case aside; one starting with it first', () => {
  const people = [{ id: 1, name: 'Ana Mara' }, { id: 2, name: 'Mara Muestra' }, { id: 3, name: 'Río Ensayo' }, { id: 4, name: 'Teo Amarillo' }];
  const named = typed => offers(people, typed).map(person => person.name);
  assert.deepEqual(named('mar'), ['Mara Muestra', 'Ana Mara']);
  assert.deepEqual(named('RIO'), ['Río Ensayo']);
  assert.deepEqual(named(' mara  mu '), ['Mara Muestra']);
  assert.deepEqual(named('ari'), [], 'not from the middle of a word');
  assert.deepEqual(named(''), []);
});

test('an offer chosen with Down is still the one Enter saves after a library change redraws the row (SPK-6)', async () => {
  const { openRow, core, doc, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  choose(doc, chipOf(host, 3), 'name');
  await settle();
  const input = host.querySelector('.name-field input');
  type(input, 'Mar');
  keydown(input, 'ArrowDown');
  await core.call('speakers.dismiss', { speaker_id: 1022 });
  await settle();
  assert.equal(doc.activeElement === input, true, 'the field kept the keyboard through the redraw');
  keydown(input, 'Enter');
  await settle();
  assert.deepEqual(names(host), ['Ana Prueba', 'Leo Ejemplo', 'Mara Muestra']);
  assert.equal((await core.call('people.list')).people.length, 4, 'no new person from the typed letters');
});
