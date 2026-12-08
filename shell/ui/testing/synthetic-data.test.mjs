import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { createLibrary, PEOPLE, TODAY } from './synthetic-data.mjs';

test('every build is the same library, and each copy is the caller\'s own', () => {
  const first = createLibrary();
  const second = createLibrary();
  assert.deepEqual(first, second);
  first.recordings[0].title = 'Changed';
  first.people[0].name = 'Changed';
  assert.notEqual(second.recordings[0].title, 'Changed');
  assert.notEqual(createLibrary().people[0].name, 'Changed');
});

test('the library holds every case a screen must show', () => {
  const byId = new Map(createLibrary().recordings.map(recording => [recording.id, recording]));
  const named = byId.get(101).speakers;
  assert.deepEqual(named.map(speaker => speaker.person_id), [1, 2, null]);
  assert.deepEqual(named[2].suggestion, { person_id: 3, score: 0.82 });
  assert.ok(byId.get(102).speakers.some(speaker => speaker.dismissed));
  assert.equal(byId.get(103).speakers_status, 'failed');
  assert.deepEqual(byId.get(104).segments.map(segment => segment.status), ['transcribed', 'failed']);
  assert.equal(byId.get(105).no_speech, true);
  assert.equal(byId.get(105).lines.length, 0);
  assert.equal(byId.get(106).deleted, true);
  assert.equal(byId.get(107).kind, 'ingest');
  assert.equal(byId.get(108).kind, 'offline');
  assert.equal(byId.get(110).audio, 'expired');
  assert.ok(byId.get(111).lines.length >= 300);
  assert.equal(byId.get(112).language, 'es');
  assert.equal(byId.get(115).started_at.slice(11, 16), '01:30');
  const states = new Set([...byId.values()].map(recording => recording.summary?.status));
  for (const state of ['ready', 'filtered', 'incomplete', 'refused', 'pending', 'unavailable']) assert.ok(states.has(state), state);
});

test('nothing is in the future, and three recordings fall on today', () => {
  const recordings = createLibrary().recordings;
  assert.ok(recordings.every(recording => recording.started_at <= `${TODAY}T15:40:00`));
  assert.equal(recordings.filter(recording => recording.started_at.startsWith(TODAY)).length, 3);
});

test('no audio and no real names: paths point into a folder no Mac has, and people are the placeholders', () => {
  const { recordings, people } = createLibrary();
  const paths = recordings.flatMap(recording => recording.speakers.map(speaker => speaker.clip)).filter(Boolean);
  assert.ok(paths.length > 0);
  assert.ok(paths.every(path => path.startsWith('/fake-core/') && !fs.existsSync(path)));
  assert.deepEqual(people.map(person => person.name), PEOPLE.map(person => person.name));
  assert.ok(people.every(person => /^(Ana|Leo|Mara|Teo) (Prueba|Ejemplo|Muestra|Ensayo)$/.test(person.name)));
});

test('an empty library has no recordings and no people', () => {
  assert.deepEqual(createLibrary({ empty: true }), { people: [], recordings: [] });
});
