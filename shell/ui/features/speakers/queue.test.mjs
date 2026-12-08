import test from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, keydown } from '../../testing/fake-dom.js';
import { startSpeakers, text } from './speakers-harness.mjs';

const slot = doc => doc.querySelector('[data-slot="voices"]');
const cards = doc => [...slot(doc).querySelectorAll('.voice-card')];
const ids = doc => cards(doc).map(card => Number(card.dataset.speakerId));
const card = (doc, id) => slot(doc).querySelector(`.voice-card[data-speaker-id="${id}"]`);
async function name(doc, id, value, settle) {
  const input = card(doc, id).querySelector('.name-field input');
  input.value = value;
  input.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  keydown(input, 'Enter');
  await settle();
}
// The unnamed, undismissed voices of the synthetic library, newest recording first.
const WAITING = [1021, 1022, 1023, 1013, 1042, 1102, 1113, 1121];

test('Voices to name lists the waiting voices newest first, each with its clip, a name field and its recording (SPK-11, SAT-10)', async () => {
  const { doc } = await startSpeakers();
  assert.equal(text(slot(doc).querySelector('.speakers-heading')), 'Voices to name 8 waiting');
  assert.deepEqual(ids(doc), WAITING);
  const first = card(doc, 1023);
  assert.equal(text(first.querySelector('.voice-speaker')), 'Speaker 3');
  assert.match(text(first.querySelector('.voice-when')), /Nov.*20.*10:30/);
  assert.equal(text(first.querySelector('.voice-talk')), '6 min of talk');
  assert.equal(first.querySelector('.clip-button').getAttribute('aria-label'), 'Play the clip of Speaker 3');
  assert.match(first.querySelector('.name-field input').getAttribute('aria-label'), /^Name for Speaker 3 of /);
  assert.ok(cards(doc).every(one => one.querySelector('.clip-button') && one.querySelector('.name-field input') && one.querySelector('.voice-dismiss')));
});

test('naming a voice here names it in its recording and takes it off the queue; Undo brings it back (SPK-11)', async () => {
  const { doc, core, settle } = await startSpeakers();
  await name(doc, 1013, 'Nina Nueva', settle);
  assert.deepEqual(ids(doc), WAITING.filter(id => id !== 1013));
  assert.equal((await core.call('library.recording', { id: 101 })).speakers[2].name, 'Nina Nueva');
  assert.equal(text(slot(doc).querySelector('.voices-done-text')), 'Speaker 3 is now Nina Nueva.');
  slot(doc).querySelector('.voices-done .speaker-undo').click();
  await settle();
  assert.deepEqual(ids(doc), WAITING);
  assert.equal(slot(doc).querySelector('.voices-done') === null, true)
});

test('Dismiss takes a voice off the queue, and it stays a numbered speaker in its recording (SPK-12, SAT-10)', async () => {
  const { doc, core, settle } = await startSpeakers();
  const dismiss = card(doc, 1022).querySelector('.voice-dismiss');
  assert.equal(text(dismiss), 'Dismiss');
  dismiss.click();
  await settle();
  assert.deepEqual(ids(doc), WAITING.filter(id => id !== 1022));
  const speaker = (await core.call('library.recording', { id: 102 })).speakers.find(s => s.id === 1022);
  assert.deepEqual([speaker.label, speaker.name, speaker.dismissed], [2, null, true]);
  assert.equal(text(slot(doc).querySelector('.voices-done-text')), 'Speaker 2 dismissed.');
  assert.equal(text(slot(doc).querySelector('.voices-done .speaker-undo')), 'Undo dismissal');
});

test('after Dismiss the keyboard lands on Undo, not on the page: the button pressed is gone', async () => {
  const { doc, settle } = await startSpeakers();
  const dismiss = card(doc, 1022).querySelector('.voice-dismiss');
  dismiss.focus();
  dismiss.click();
  await settle();
  assert.equal(doc.activeElement === slot(doc).querySelector('.voices-done .speaker-undo'), true);
});

test('with suggestions on, a card shows its offer; Yes names the voice, Not them takes the offer away (SPK-10, SPK-11)', async () => {
  const { doc, core, settle } = await startSpeakers({ settings: { suggest_names: true } });
  assert.equal(text(card(doc, 1023).querySelector('.speaker-offer-text')), 'Sounds like Mara Muestra');
  assert.equal(card(doc, 1021).querySelector('.speaker-offer') === null, true)
  card(doc, 1013).querySelector('.speaker-offer [data-answer="not_them"]').click();
  await settle();
  assert.equal(card(doc, 1013).querySelector('.speaker-offer') === null, true)
  card(doc, 1023).querySelector('.speaker-offer [data-answer="yes"]').click();
  await settle();
  assert.equal(card(doc, 1023) === null, true);
  assert.equal((await core.call('library.recording', { id: 102 })).speakers[2].person_id, 3);
});

test('Open recording opens the reader at that voice\'s recording', async () => {
  const { doc, env } = await startSpeakers();
  card(doc, 1113).querySelector('.voice-open').click();
  assert.equal(env.location.hash, '#/rec/111');
});

test('a voice named in the reader leaves the queue: the queue follows every change of the library', async () => {
  const { doc, settle, openRow } = await startSpeakers();
  const { host } = await openRow(101);
  host.querySelector('.speaker-chip[data-label="3"] .speaker-actions').click();
  doc.querySelector('.popover [data-id="merge:1011"]').click();
  await settle();
  assert.deepEqual(ids(doc), WAITING.filter(id => id !== 1013));
});

test('an empty queue draws nothing, so the home screen hides its place', async () => {
  const { doc } = await startSpeakers({ core: { empty: true } });
  assert.equal(slot(doc).children.length, 0);
});

test('a long queue shows a first page and Show more for the rest, newest first', async () => {
  const started = await startSpeakers({ home: false });
  const r = started.core.data.recordings.find(one => one.id === 111);
  for (let at = 0; at < 12; at += 1) r.speakers.push({ ...r.speakers[2], id: 9000 + at, label: 4 + at });
  const { mountVoices } = await import('./speakers.js');
  const host = started.doc.createElement('div');
  started.doc.body.append(host);
  mountVoices(host, started.app);
  await started.settle();
  assert.equal(host.querySelectorAll('.voice-card').length, 12);
  assert.equal(text(host.querySelector('.speakers-heading')), 'Voices to name 20 waiting');
  host.querySelector('.voices-more').click();
  await started.settle();
  assert.equal(host.querySelectorAll('.voice-card').length, 20);
  assert.equal(host.querySelector('.voices-more') === null, true)
});

test('the queue speaks Spanish', async () => {
  const { doc } = await startSpeakers({ settings: { language: 'es' } });
  assert.equal(text(slot(doc).querySelector('.speakers-heading')), 'Voces por nombrar 8 en espera');
  assert.equal(text(card(doc, 1023).querySelector('.voice-speaker')), 'Hablante 3');
  assert.equal(text(card(doc, 1023).querySelector('.voice-dismiss')), 'Descartar');
});

test('what is typed in a card survives a redraw from an edit elsewhere, and keeps focus', async () => {
  const { doc, settle, openRow } = await startSpeakers();
  const input = card(doc, 1021).querySelector('.name-field input');
  input.focus();
  input.value = 'Half typ';
  input.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  const { host } = await openRow(101);
  host.querySelector('.speaker-chip[data-label="3"] .speaker-actions').click();
  doc.querySelector('.popover [data-id="merge:1011"]').click();
  input.focus();
  await settle();
  assert.deepEqual(ids(doc), WAITING.filter(id => id !== 1013), 'the queue was drawn again');
  const now = card(doc, 1021).querySelector('.name-field input');
  assert.equal(now.value, 'Half typ');
  assert.equal(doc.activeElement === now, true);
});

test('the queue speaks the language the core switches to', async () => {
  const { doc, core, settle } = await startSpeakers();
  await core.call('settings.set', { values: { language: 'es' } });
  await settle();
  assert.equal(text(card(doc, 1023).querySelector('.voice-speaker')), 'Hablante 3');
});

const offered = (doc, id) => [...card(doc, id).querySelectorAll('.name-options [role="option"]')].map(text);
async function typeIn(doc, id, value, settle) {
  const input = card(doc, id).querySelector('.name-field input');
  input.focus();
  await settle();
  input.value = value;
  input.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  await settle();
}

test('a name just given in one card is offered in the next: each field reads the known names when it takes focus (SPK-6)', async () => {
  const { doc, settle } = await startSpeakers();
  await name(doc, 1013, 'Nina Nueva', settle);
  await typeIn(doc, 1021, 'Nin', settle);
  assert.deepEqual(offered(doc, 1021), ['Nina Nueva']);
});

test('a person deleted since the queue was drawn is no longer offered', async () => {
  const { doc, core, settle } = await startSpeakers();
  await core.call('people.delete', { person_id: 3 });
  await settle();
  await typeIn(doc, 1021, 'Mar', settle);
  assert.deepEqual(offered(doc, 1021), []);
});

test('Show more stops at the most voices the core reads at once (500), so the queue keeps refreshing', async () => {
  const started = await startSpeakers({ home: false });
  const r = started.core.data.recordings.find(one => one.id === 111);
  for (let at = 0; at < 505; at += 1) r.speakers.push({ ...r.speakers[2], id: 20000 + at, label: 4 + at });
  const { mountVoices } = await import('./speakers.js');
  const host = started.doc.createElement('div');
  started.doc.body.append(host);
  mountVoices(host, started.app);
  await started.settle();
  for (let press = 0; press < 60 && host.querySelector('.voices-more'); press += 1) {
    host.querySelector('.voices-more').click();
    await started.settle();
  }
  assert.equal(host.querySelectorAll('.voice-card').length, 500);
  assert.equal(host.querySelector('.voices-more') === null, true);
});

test('an offer chosen with Down is still the one Enter saves after a library change redraws the queue (SPK-6)', async () => {
  const { doc, core, settle } = await startSpeakers();
  await typeIn(doc, 1021, 'Mar', settle);
  const input = card(doc, 1021).querySelector('.name-field input');
  keydown(input, 'ArrowDown');
  await core.call('speakers.unname', { speaker_id: 1011 });
  await settle();
  assert.equal(doc.activeElement === input, true, 'the field kept the keyboard through the redraw');
  keydown(input, 'Enter');
  await settle();
  assert.equal((await core.call('library.recording', { id: 102 })).speakers[0].person_id, 3, 'named as the person offered');
  assert.equal((await core.call('people.list')).people.length, 4, 'no new person from the typed letters');
});
