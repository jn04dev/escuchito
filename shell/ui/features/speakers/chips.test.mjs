import test from 'node:test';
import assert from 'node:assert/strict';
import { startSpeakers, text } from './speakers-harness.mjs';

const chips = host => [...host.querySelectorAll('.speaker-chip')];
const names = host => chips(host).map(chip => text(chip.querySelector('.speaker-name')));

test('a labelled recording shows one chip per speaker, by name or number, with its talk time (UI-6, SPK-2)', async () => {
  const { openRow } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  assert.deepEqual(names(host), ['Ana Prueba', 'Leo Ejemplo', 'Speaker 3']);
  assert.deepEqual(chips(host).map(chip => text(chip.querySelector('.speaker-talk'))), ['5 min', '3 min', '2 min']);
  assert.equal(host.querySelector('.speaker-state') === null, true, 'no plain line beside the chips')
});

test('a speaker merged into another has no chip of its own; a dismissed one keeps its chip (SPK-12)', async () => {
  const { openRow } = await startSpeakers({ home: false });
  assert.deepEqual(names((await openRow(104)).host), ['Teo Ensayo', 'Speaker 2']);
  assert.deepEqual(names((await openRow(102)).host), ['Speaker 1', 'Speaker 2', 'Speaker 3', 'Speaker 4']);
});

test('each chip\'s clip button plays that speaker\'s clip and stops it, one clip at a time (UI-6, SPK-5)', async () => {
  const { openRow, player } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  const [first, , third] = chips(host).map(chip => chip.querySelector('.clip-button'));
  assert.equal(first.getAttribute('aria-label'), 'Play the clip of Ana Prueba');
  first.click();
  assert.deepEqual(player.played, ['/fake-core/clips/1011.m4a']);
  assert.equal(first.getAttribute('aria-pressed'), 'true');
  assert.equal(first.getAttribute('aria-label'), 'Stop the clip of Ana Prueba');
  third.click();
  assert.equal(player.playing(), '/fake-core/clips/1013.m4a');
  assert.equal(first.getAttribute('aria-pressed'), 'false', 'the first stops when another starts');
  third.click();
  assert.equal(player.playing(), null);
  assert.equal(third.getAttribute('aria-pressed'), 'false');
});

test('a clip that cannot be played says so in a toast, and its button is ready again', async () => {
  const { openRow, player, doc } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  const button = chips(host)[2].querySelector('.clip-button');
  button.click();
  player.fail();
  assert.equal(text(doc.querySelector('.toast-error .toast-text')), 'The clip of Speaker 3 could not be played.');
  assert.equal(button.getAttribute('aria-pressed'), 'false');
});

test('a speaker with no clip (withdrawn after an edit, not cut again yet) has a disabled clip button', async () => {
  const { openRow, core, player } = await startSpeakers({ home: false });
  const view = await core.call('library.recording', { id: 101 });
  const { host } = await openRow(101, { recording: { ...view, speakers: view.speakers.map(s => (s.label === 2 ? { ...s, clip: null } : s)) } });
  const button = chips(host)[1].querySelector('.clip-button');
  assert.equal(button.disabled, true);
  assert.equal(button.getAttribute('aria-label'), 'No clip yet for Leo Ejemplo');
  button.click();
  assert.deepEqual(player.played, []);
});

test('a talk under a minute reads in seconds, and the chips speak Spanish', async () => {
  const { openRow, core } = await startSpeakers({ home: false, settings: { language: 'es' } });
  const view = await core.call('library.recording', { id: 112 });
  const { host } = await openRow(112, { recording: { ...view, speakers: view.speakers.map((s, at) => ({ ...s, talk_s: at ? 42.4 : s.talk_s })) } });
  assert.deepEqual(names(host), ['Hablante 1', 'Teo Ensayo']);
  assert.deepEqual(chips(host).map(chip => text(chip.querySelector('.speaker-talk'))), ['5 min', '42 s']);
});

test('the row speaks the language the core switches to, while it is open', async () => {
  const { openRow, core, settle } = await startSpeakers({ home: false });
  const { host } = await openRow(101);
  await core.call('settings.set', { values: { language: 'es' } });
  await settle();
  assert.deepEqual(names(host), ['Ana Prueba', 'Leo Ejemplo', 'Hablante 3']);
});

test('an unmounted row draws nothing more and hears no change', async () => {
  const { openRow, core, settle } = await startSpeakers({ home: false });
  const { host, region } = await openRow(101);
  region.unmount();
  assert.equal(host.children.length, 0);
  await core.call('speakers.unname', { speaker_id: 1011 });
  await settle();
  assert.equal(host.children.length, 0);
});
