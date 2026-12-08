import test from 'node:test';
import assert from 'node:assert/strict';
import { startSpeakers, text } from './speakers-harness.mjs';

const chipOf = (host, label) => host.querySelector(`.speaker-chip[data-label="${label}"]`);
const names = host => [...host.querySelectorAll('.speaker-chip .speaker-name')].map(text);
const offers = host => [...host.querySelectorAll('.speaker-offer')].map(offer => text(offer.querySelector('.speaker-offer-text')));
const ON = { suggest_names: true };

test('with "Suggest names" off, no voice is offered a name (SPK-9, SAT-12)', async () => {
  const { openRow } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  assert.deepEqual(offers(host), []);
});

test('with it on, an unnamed voice shows "Sounds like <name>" with Yes and Not them, and is not named by it (SPK-10)', async () => {
  const { openRow } = await startSpeakers({ home: false, settings: ON });
  const { host } = await openRow(101);
  assert.deepEqual(offers(host), ['Sounds like Mara Muestra']);
  const offer = chipOf(host, 3).querySelector('.speaker-offer');
  assert.deepEqual([...offer.querySelectorAll('button')].map(text), ['Yes', 'Not them']);
  assert.deepEqual(names(host), ['Ana Prueba', 'Leo Ejemplo', 'Speaker 3'], 'nobody named by the offer itself');
});

test('Yes names the voice as that person; the answer can be undone (SAT-12)', async () => {
  const { openRow, core, settle } = await startSpeakers({ home: false, settings: ON });
  const { host } = await openRow(101);
  chipOf(host, 3).querySelector('.speaker-offer [data-answer="yes"]').click();
  await settle();
  assert.deepEqual(names(host), ['Ana Prueba', 'Leo Ejemplo', 'Mara Muestra']);
  assert.deepEqual(offers(host), []);
  assert.equal((await core.call('library.recording', { id: 101 })).speakers[2].person_id, 3);
  assert.equal(text(host.querySelector('.speaker-undo')), 'Undo answer');
});

test('Not them takes the offer away, names nobody, and it is not offered again (SAT-12)', async () => {
  const { openRow, core, settle } = await startSpeakers({ home: false, settings: ON });
  const { host } = await openRow(101);
  chipOf(host, 3).querySelector('.speaker-offer [data-answer="not_them"]').click();
  await settle();
  assert.deepEqual(offers(host), []);
  assert.deepEqual(names(host), ['Ana Prueba', 'Leo Ejemplo', 'Speaker 3']);
  const again = await openRow(101);
  assert.deepEqual(offers(again.host), []);
  assert.deepEqual((await core.call('speakers.suggestion', { session_id: 101 })).suggestions, []);
});

test('turning the switch off hides the offers at once; on again shows them (SAT-12)', async () => {
  const { openRow, core, settle } = await startSpeakers({ home: false, settings: ON });
  const { host } = await openRow(101);
  await core.call('settings.set', { values: { suggest_names: false } });
  await settle();
  assert.deepEqual(offers(host), []);
  await core.call('settings.set', { values: { suggest_names: true } });
  await settle();
  assert.deepEqual(offers(host), ['Sounds like Mara Muestra']);
});

test('a recording in Deleted shows no offer to answer', async () => {
  const { openRow, core } = await startSpeakers({ home: false, settings: ON });
  const view = await core.call('library.recording', { id: 101 });
  const { host } = await openRow(101, { recording: { ...view, deleted: true } });
  assert.deepEqual(offers(host), []);
});
