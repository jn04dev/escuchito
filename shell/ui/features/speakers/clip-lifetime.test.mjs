import test from 'node:test';
import assert from 'node:assert/strict';
import { startSpeakers } from './speakers-harness.mjs';
import { mountVoices } from './speakers.js';
import { createClipPlayer } from './clip.js';
import { sessionFor, setClipPlayer } from './session.js';

// The clip buttons the window keeps track of, against those the document shows.
const registered = app => [...sessionFor(app).clipButtons.values()].reduce((sum, entries) => sum + entries.size, 0);
const shown = doc => [...doc.querySelectorAll('.clip-button')].filter(button => !button.disabled).length;

// The window's real clip player over an audio element at the media boundary that plays nothing.
function realPlayer(app) {
  const audio = () => ({ src: '', paused: true, addEventListener() {}, play() { this.paused = false; return Promise.resolve(); }, pause() { this.paused = true; } });
  const player = createClipPlayer({ doc: app.doc, toUrl: path => path, makeAudio: audio });
  setClipPlayer(app, player);
  return player;
}
const chipClip = (host, label) => host.querySelector(`.speaker-chip[data-label="${label}"] .clip-button`);

test('a clip stops when the row that played it unmounts', async () => {
  const { app, openRow } = await startSpeakers({ home: false });
  const player = realPlayer(app);
  const { host, region } = await openRow(101);
  chipClip(host, 1).click();
  assert.equal(player.playing(), '/fake-core/clips/1011.m4a');
  region.unmount();
  assert.equal(player.playing(), null);
});

test('a clip of the recording the reader leaves stops, though its row is still drawn', async () => {
  const { app, settle, openRow } = await startSpeakers({ home: false });
  const player = realPlayer(app);
  app.router.navigate({ name: 'reader', id: 101, line: null });
  const { host } = await openRow(101);
  chipClip(host, 2).click();
  assert.equal(player.playing(), '/fake-core/clips/1012.m4a');
  app.router.navigate({ name: 'home' });
  await settle();
  assert.equal(player.playing(), null);
});

test('a clip stops when an edit takes its chip away (merged into another speaker)', async () => {
  const { app, doc, settle, openRow } = await startSpeakers({ home: false });
  const player = realPlayer(app);
  const { host } = await openRow(101);
  chipClip(host, 2).click();
  host.querySelector('.speaker-chip[data-label="2"] .speaker-actions').click();
  doc.querySelector('.popover [data-id="merge:1011"]').click();
  await settle();
  assert.equal(host.querySelector('.speaker-chip[data-label="2"]') === null, true);
  assert.equal(player.playing(), null);
});

test('a clip played from Voices to name keeps playing when a reader opens', async () => {
  const { app, doc, settle, openRow } = await startSpeakers();
  const player = realPlayer(app);
  doc.querySelector('[data-slot="voices"] .voice-card[data-speaker-id="1113"] .clip-button').click();
  const playing = player.playing();
  assert.ok(playing);
  app.router.navigate({ name: 'reader', id: 101, line: null });
  await openRow(101);
  await settle();
  assert.equal(player.playing(), playing);
});

test('redraws keep one clip registration per clip button shown, and none once the views unmount', async () => {
  const { doc, core, app, settle, openRow } = await startSpeakers({ home: false });
  const { region: row } = await openRow(101);
  const host = doc.createElement('div');
  doc.body.append(host);
  const queue = mountVoices(host, app);
  await settle();
  for (let round = 0; round < 5; round += 1) {
    await core.call('speakers.name', { speaker_id: 1011, person_id: 1 });
    await settle();
  }
  assert.ok(shown(doc) > 0);
  assert.equal(registered(app), shown(doc));
  row.unmount();
  queue.unmount();
  assert.equal(sessionFor(app).clipButtons.size, 0);
});
