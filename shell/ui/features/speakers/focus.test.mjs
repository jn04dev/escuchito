import test from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, keydown } from '../../testing/fake-dom.js';
import { startSpeakers } from './speakers-harness.mjs';
import { mountPeople, mountTurnActions, mountVoices } from './speakers.js';

// UI-15: when a redraw or an edit takes away the control that has the keyboard, the keyboard
// lands on that control drawn again, or on a set place nearby, never on the page.
const chipOf = (host, label) => host.querySelector(`.speaker-chip[data-label="${label}"]`);
const voices = doc => doc.querySelector('[data-slot="voices"]');
const isA = (element, name) => !!element?.classList?.contains(name);
function choose(doc, chip, id) {
  chip.querySelector('.speaker-actions').click();
  doc.querySelector(`.popover [data-id="${id}"]`).click();
}
function mountIn(doc, mount, app) {
  const host = doc.createElement('div');
  doc.body.append(host);
  mount(host, app);
  return host;
}

test('after Undo in the row the keyboard lands on a speaker\'s name, not on the page', async () => {
  const { openRow, doc, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  choose(doc, chipOf(host, 2), 'unname');
  await settle();
  const undo = host.querySelector('.speaker-undo');
  undo.focus();
  undo.click();
  await settle();
  assert.equal(host.querySelector('.speaker-undo') === null, true);
  assert.equal(isA(doc.activeElement, 'speaker-name') && host.contains(doc.activeElement), true);
});

test('after Undo in Voices to name the keyboard lands on a card', async () => {
  const { doc, settle } = await startSpeakers();
  const input = voices(doc).querySelector('.voice-card[data-speaker-id="1013"] .name-field input');
  input.focus();
  input.value = 'Nina Nueva';
  input.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  keydown(input, 'Enter');
  await settle();
  const undo = voices(doc).querySelector('.voices-done .speaker-undo');
  undo.focus();
  undo.click();
  await settle();
  assert.equal(voices(doc).querySelector('.voices-done') === null, true);
  assert.equal(voices(doc).querySelector('.voice-cards').contains(doc.activeElement), true);
});

test('after Show more the keyboard lands on the first card it brought', async () => {
  const started = await startSpeakers({ home: false });
  const r = started.core.data.recordings.find(one => one.id === 111);
  for (let at = 0; at < 12; at += 1) r.speakers.push({ ...r.speakers[2], id: 9000 + at, label: 4 + at });
  const host = mountIn(started.doc, mountVoices, started.app);
  await started.settle();
  const more = host.querySelector('.voices-more');
  more.focus();
  more.click();
  await started.settle();
  const cards = host.querySelectorAll('.voice-card');
  assert.equal(cards.length, 20);
  assert.equal(started.doc.activeElement === cards[12].querySelector('.clip-button'), true);
});

test('after Show all in People the keyboard stays on the toggle', async () => {
  const started = await startSpeakers({ home: false });
  for (let at = 0; at < 11; at += 1) started.core.data.people.push({ id: 50 + at, name: `Zeta Prueba ${String(at).padStart(2, '0')}`, voiceprints: 0 });
  const host = mountIn(started.doc, mountPeople, started.app);
  await started.settle();
  const all = host.querySelector('.people-all');
  all.focus();
  all.click();
  assert.equal(host.querySelectorAll('.person').length, 15);
  assert.equal(started.doc.activeElement === host.querySelector('.people-all'), true);
});

test('a library change redraws the row and the keyboard stays on the same speaker\'s clip button', async () => {
  const { openRow, core, doc, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  const before = chipOf(host, 2).querySelector('.clip-button');
  before.focus();
  await core.call('speakers.dismiss', { speaker_id: 1022 });
  await settle();
  const after = chipOf(host, 2).querySelector('.clip-button');
  assert.equal(after === before, false, 'the row was drawn again');
  assert.equal(doc.activeElement === after, true);
});

test('after a turn is moved the keyboard lands on the row\'s Undo, as the reader will redraw its turns', async () => {
  const started = await startSpeakers({ home: false });
  const { doc, settle, openRow } = started;
  const { host: row, recording } = await openRow(101);
  const host = doc.createElement('div');
  doc.body.append(host);
  mountTurnActions(host, started.app, recording, recording.rows.find(one => one.type === 'line'));
  host.querySelector('.turn-move').click();
  doc.querySelector('.popover .menu-item').click();
  await settle();
  assert.equal(doc.activeElement === row.querySelector('.speaker-undo'), true);
});

test('a reader that mounts the row again (on a library change) keeps the keyboard\'s place in it', async () => {
  const { openRow, core, doc, settle } = await startSpeakers({ home: false });
  const first = await openRow(101);
  chipOf(first.host, 2).querySelector('.clip-button').focus();
  first.region.unmount();
  await core.call('speakers.dismiss', { speaker_id: 1022 });
  const again = await openRow(101);
  await settle();
  assert.equal(doc.activeElement === chipOf(again.host, 2).querySelector('.clip-button'), true);
});
