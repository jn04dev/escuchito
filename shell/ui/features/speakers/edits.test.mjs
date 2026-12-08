import test from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, keydown } from '../../testing/fake-dom.js';
import { startSpeakers, text } from './speakers-harness.mjs';
import * as speakers from './speakers.js';

const chipOf = (host, label) => host.querySelector(`.speaker-chip[data-label="${label}"]`);
const names = host => [...host.querySelectorAll('.speaker-chip .speaker-name')].map(text);
const menu = (doc, chip) => {
  chip.querySelector('.speaker-actions').click();
  return [...doc.querySelectorAll('.popover .menu-item')].map(item => [item.dataset.id, text(item)]);
};
function choose(doc, chip, id) {
  chip.querySelector('.speaker-actions').click();
  const entry = doc.querySelector(`.popover [data-id="${id}"]`);
  assert.ok(entry, `the menu offers ${id}`);
  entry.click();
}
const undoButton = host => host.querySelector('.speaker-undo');
async function rename(host, label, name, settle) {
  chipOf(host, label).querySelector('.speaker-name').click();
  const input = host.querySelector('.name-field input');
  input.value = name;
  input.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  keydown(input, 'Enter');
  await settle();
}

test('a chip\'s menu offers naming, removing a name, and "same person as" each other speaker', async () => {
  const { openRow, doc } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  assert.deepEqual(menu(doc, chipOf(host, 1)), [['name', 'Change name…'], ['unname', 'Remove name'],
    ['merge:1012', 'Same person as Leo Ejemplo'], ['merge:1013', 'Same person as Speaker 3']]);
  doc.querySelector('.popover .menu-item').click();
  assert.deepEqual(menu(doc, chipOf(host, 3)).map(([id]) => id), ['name', 'merge:1011', 'merge:1012'], 'no Remove name without a name');
});

test('Remove name numbers the speaker again, in every turn (SPK-7)', async () => {
  const { openRow, core, doc, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  choose(doc, chipOf(host, 1), 'unname');
  await settle();
  assert.deepEqual(names(host), ['Speaker 1', 'Leo Ejemplo', 'Speaker 3']);
  const rows = (await core.call('library.recording', { id: 101 })).rows.filter(row => row.speaker?.id === 1011);
  assert.ok(rows.length && rows.every(row => row.speaker.name === null));
});

test('after a merge from its menu the keyboard lands on Undo: the chip whose menu it was is gone', async () => {
  const { openRow, doc, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(102);
  choose(doc, chipOf(host, 2), 'merge:1021');
  await settle();
  assert.equal(doc.activeElement === undoButton(host), true);
});

test('"Same person as" merges two speakers into one, whose chip holds both their turns (SPK-7)', async () => {
  const { openRow, core, doc, settle } = await startSpeakers({ home: false });
  const before = (await core.call('library.recording', { id: 102 })).rows.filter(row => row.speaker?.id === 1022).length;
  const { host } = await openRow(102);
  choose(doc, chipOf(host, 2), 'merge:1021');
  await settle();
  assert.deepEqual(names(host), ['Speaker 1', 'Speaker 3', 'Speaker 4']);
  const after = await core.call('library.recording', { id: 102 });
  assert.ok(before > 0);
  assert.equal(after.rows.filter(row => row.speaker?.id === 1022).length, 0);
  assert.equal(after.speakers.length, 3);
});

test('a recording with one speaker offers no merge; one in Deleted offers no edit at all', async () => {
  const { openRow, core, doc } = await startSpeakers({ home: false });
  const one = await core.call('library.recording', { id: 101 });
  const { host } = await openRow(101, { recording: { ...one, speakers: one.speakers.slice(0, 1) } });
  assert.deepEqual(menu(doc, chipOf(host, 1)).map(([id]) => id), ['name', 'unname']);
  doc.querySelector('.popover .menu-item').click();
  const gone = await core.call('library.recording', { id: 199 });
  const deleted = (await openRow(199, { recording: gone })).host;
  assert.equal(deleted.querySelectorAll('.speaker-actions').length, 0);
  assert.ok([...deleted.querySelectorAll('.speaker-name')].every(button => button.disabled));
});

// SAT-10: each of naming, merge, renaming and un-naming can be undone straight after.
const EDITS = [
  ['naming', 102, async ({ host, settle }) => rename(host, 1, 'Nina Nueva', settle), 'Undo naming', ['Speaker 1', 'Speaker 2', 'Speaker 3', 'Speaker 4']],
  ['renaming', 101, async ({ host, settle }) => rename(host, 1, 'Ana Otra', settle), 'Undo naming', ['Ana Prueba', 'Leo Ejemplo', 'Speaker 3']],
  ['un-naming', 101, async ({ host, doc, settle }) => { choose(doc, chipOf(host, 2), 'unname'); await settle(); }, 'Undo removing the name', ['Ana Prueba', 'Leo Ejemplo', 'Speaker 3']],
  ['merging', 101, async ({ host, doc, settle }) => { choose(doc, chipOf(host, 3), 'merge:1011'); await settle(); }, 'Undo merge', ['Ana Prueba', 'Leo Ejemplo', 'Speaker 3']],
];

test('Undo reverts the last speaker edit of the open recording, straight after each kind (SPK-7, SAT-10)', async () => {
  for (const [name, id, edit, label, restored] of EDITS) {
    const { openRow, core, doc, settle } = await startSpeakers({ home: false });
    const { host } = await openRow(id);
    assert.equal(undoButton(host) === null, true, `${name}: nothing to undo before an edit`)
    const before = (await core.call('library.recording', { id })).rows.map(row => row.speaker?.id ?? null);
    await edit({ host, doc, settle });
    assert.notDeepEqual(names(host), restored, `${name}: the edit shows`);
    assert.equal(text(undoButton(host)), label, name);
    undoButton(host).click();
    await settle();
    assert.deepEqual(names(host), restored, name);
    assert.deepEqual((await core.call('library.recording', { id })).rows.map(row => row.speaker?.id ?? null), before, `${name}: every turn as before`);
    assert.equal(undoButton(host) === null, true, `${name}: one step only`)
  }
});

test('the next edit replaces the Undo, and an edit of another recording ends this one\'s', async () => {
  const { openRow, doc, settle } = await startSpeakers({ home: false });
  const first = (await openRow(101)).host;
  choose(doc, chipOf(first, 2), 'unname');
  await settle();
  assert.equal(text(undoButton(first)), 'Undo removing the name');
  choose(doc, chipOf(first, 3), 'merge:1011');
  await settle();
  assert.equal(text(undoButton(first)), 'Undo merge');
  const other = (await openRow(102)).host;
  choose(doc, chipOf(other, 1), 'merge:1022');
  await settle();
  assert.equal(undoButton(first) === null, true, 'the app keeps one Undo: the last edit\'s')
  assert.equal(text(undoButton(other)), 'Undo merge');
});

test('closing the recording ends its Undo: the core is told (speakers.undo closed)', async () => {
  const { openRow, core, app, doc, settle } = await startSpeakers({ home: false });
  app.router.navigate({ name: 'reader', id: 101, line: null });
  const { host } = await openRow(101);
  choose(doc, chipOf(host, 2), 'unname');
  await settle();
  app.router.navigate({ name: 'reader', id: 101, line: '1011:12' });
  await settle();
  assert.equal(text(undoButton(host)), 'Undo removing the name', 'a move to another line keeps it open');
  app.router.navigate({ name: 'home' });
  await settle();
  await assert.rejects(core.call('speakers.undo', { session_id: 101 }), /nothing to undo/);
  assert.equal(undoButton(host) === null, true)
});

test('an Undo the core refuses shows its words and leaves no Undo button', async () => {
  const { openRow, core, doc, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  choose(doc, chipOf(host, 2), 'unname');
  await settle();
  await core.call('speakers.undo', { session_id: 101, closed: true });
  undoButton(host).click();
  await settle();
  assert.match(text(doc.querySelector('.toast-error')), /nothing to undo in recording 101/);
  assert.equal(undoButton(host) === null, true)
});

test('the feature exports undoEnded, so "Delete all saved voices" (L20) can end the window\'s Undo', async () => {
  const { openRow, app, doc, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  choose(doc, chipOf(host, 2), 'unname');
  await settle();
  assert.equal(typeof speakers.undoEnded, 'function');
  speakers.undoEnded(app);
  assert.equal(undoButton(host) === null, true);
});
