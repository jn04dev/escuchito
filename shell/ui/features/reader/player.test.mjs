import test from 'node:test';
import assert from 'node:assert/strict';
import { openReader, recordCalls } from './test-kit.mjs';
import { FakeEvent, keydown } from '../../testing/fake-dom.js';

const ASSET = id => `http://asset.localhost/${encodeURIComponent(`/fake-core/kept/${id}.m4a`)}`;
const playing = audio => audio.find(one => !one.paused) ?? null;
const select = (element, value) => { element.value = value; element.dispatchEvent(new FakeEvent('change', { bubbles: true })); };

test('kept audio has a player: the list library.audio gives, through the asset protocol, the first file loaded on open (AUD-3, AUD-4)', async () => {
  const calls = [];
  const { reader, audio } = await openReader({ hash: '#/rec/111', wrap: recordCalls(calls) });
  assert.deepEqual(calls.filter(([method]) => method === 'library.audio'), [['library.audio', { session_id: 111 }]]);
  assert.ok(reader.querySelector('.player'));
  assert.deepEqual(audio.map(one => one.src), [ASSET(1111), ASSET(1112)]);
  assert.equal(reader.querySelector('.player-time').textContent, '0:00 / 1:30:00');
  assert.equal(reader.querySelector('.player-play').getAttribute('aria-label'), 'Play');
});

test('a recording with no kept audio has no player', async () => {
  const { reader, audio } = await openReader({ hash: '#/rec/108' });
  assert.ok(!reader.querySelector('.player'), 'no player');
  assert.equal(audio.length, 0);
});

test('play and pause; the time, the scrubber and the spoken line follow the position, and the first play is timed (UI-6, AUD-3)', async () => {
  const { reader, audio, window } = await openReader({ hash: '#/rec/111' });
  const play = reader.querySelector('.player-play');
  window.clock.now = 2000;
  play.click();
  assert.equal(playing(audio), audio[0]);
  assert.equal(play.getAttribute('aria-label'), 'Pause');
  window.clock.now = 2350;
  audio[0].emit('playing');
  assert.equal(reader.querySelector('.player').dataset.firstPlayMs, '350');
  const third = reader.querySelectorAll('.piece')[2];
  audio[0].currentTime = Number(third.dataset.start) + 1;
  audio[0].emit('timeupdate');
  assert.deepEqual([...reader.querySelectorAll('.piece[data-playing]')].map(piece => piece.dataset.start), [third.dataset.start]);
  assert.equal(reader.querySelector('.player-scrubber').value, String(Math.floor(Number(third.dataset.start) + 1)));
  play.click();
  assert.equal(playing(audio), null);
});

test('clicking a line plays from it, across files on the session clock; a selection being made does not', async () => {
  const { reader, audio, window } = await openReader({ hash: '#/rec/111' });
  const later = [...reader.querySelectorAll('.piece')].find(piece => Number(piece.dataset.start) > 2000 && Number(piece.dataset.start) < 3600);
  later.click();
  const now = playing(audio);
  assert.equal(now.src, ASSET(1112));
  assert.equal(now.currentTime, Number(later.dataset.start) - 1800);
  now.pause();
  window.getSelection = () => ({ isCollapsed: false, toString: () => 'some words' });
  reader.querySelectorAll('.piece')[0].click();
  assert.equal(playing(audio), null);
});

test('back and forward 15 seconds, the scrubber and the speed', async () => {
  const { reader, audio } = await openReader({ hash: '#/rec/111' });
  const scrubber = reader.querySelector('.player-scrubber');
  scrubber.value = '1900';
  scrubber.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  assert.equal(audio.find(one => one.src === ASSET(1112)).currentTime, 100);
  reader.querySelector('.player-forward').click();
  assert.equal(reader.querySelector('.player-time').textContent, '31:55 / 1:30:00');
  reader.querySelector('.player-back').click();
  reader.querySelector('.player-back').click();
  assert.equal(reader.querySelector('.player-time').textContent, '31:25 / 1:30:00');
  select(reader.querySelector('.player-speed'), '1.5');
  assert.deepEqual(audio.map(one => one.playbackRate), [1.5, 1.5]);
});

test('opened at a line, the line is marked and the player stands there (UI-5)', async () => {
  const kit = await openReader({ hash: '#/rec/111' });
  const target = [...kit.reader.querySelectorAll('.piece')][40];
  const { reader, audio } = await openReader({ hash: `#/rec/111/${encodeURIComponent(target.dataset.line)}` });
  const marked = [...reader.querySelectorAll('[data-marked]')];
  assert.deepEqual(marked.map(piece => piece.dataset.line), [target.dataset.line]);
  const holder = audio.find(one => one.src === ASSET(Number(target.dataset.line.split(':')[0])));
  assert.ok(holder, 'the file holding the line is loaded');
  assert.equal(playing(audio), null, 'opening at a line does not play');
});

test('audio the page cannot play says so, and the player stops', async () => {
  const { reader, audio } = await openReader({ hash: '#/rec/111' });
  reader.querySelector('.player-play').click();
  audio[0].emit('error');
  assert.equal(reader.querySelector('.player-error').hidden, false);
  assert.equal(reader.querySelector('.player-error').textContent, 'This audio could not be played.');
  assert.equal(playing(audio), null);
});

test('closing the reader stops the audio and lets go of its files', async () => {
  const { reader, audio, root } = await openReader({ hash: '#/rec/111' });
  reader.querySelector('.player-play').click();
  root.querySelector('.reader-close').click();
  assert.equal(playing(audio), null);
  assert.ok(audio.every(one => one.src === ''));
});

test('the keys: Space plays and pauses, Up and Down move through the turns, Enter plays from one, Esc closes (UI-15)', async () => {
  const { reader, audio, doc, app } = await openReader({ hash: '#/rec/111' });
  const body = reader.querySelector('.reader-transcript');
  keydown(body, ' ');
  assert.equal(playing(audio), audio[0]);
  keydown(body, ' ');
  assert.equal(playing(audio), null);
  keydown(body, 'ArrowDown');
  const turns = [...reader.querySelectorAll('.turn')];
  assert.ok(doc.activeElement === turns[0], 'focus on turns[0]');
  keydown(doc.activeElement, 'ArrowDown');
  assert.ok(doc.activeElement === turns[1], 'focus on turns[1]');
  keydown(doc.activeElement, 'ArrowUp');
  assert.ok(doc.activeElement === turns[0], 'focus on turns[0]');
  keydown(doc.activeElement, 'ArrowDown');
  keydown(doc.activeElement, 'Enter');
  assert.equal(playing(audio).currentTime, Number(turns[1].querySelector('.piece').dataset.start));
  keydown(doc.activeElement, 'Escape');
  assert.equal(app.router.current().name, 'home');
});

test('a focused button keeps Space for itself', async () => {
  const { reader, audio } = await openReader({ hash: '#/rec/111' });
  const event = keydown(reader.querySelector('.player-forward'), ' ');
  assert.equal(event.defaultPrevented, false);
  assert.equal(playing(audio), null);
});

test('while it plays the spoken line is kept in view, until the user scrolls; "Follow the spoken line" brings it back (UI-6)', async () => {
  const { reader, audio } = await openReader({ hash: '#/rec/111' });
  const scrolled = [];
  for (const piece of reader.querySelectorAll('.piece')) piece.scrollIntoView = () => scrolled.push(piece.dataset.start);
  const [first, second, third] = [...reader.querySelectorAll('.piece')];
  const follow = reader.querySelector('.player-follow');
  reader.querySelector('.player-play').click();
  audio[0].currentTime = Number(first.dataset.start) + 0.5;
  audio[0].emit('timeupdate');
  assert.deepEqual(scrolled, [first.dataset.start]);
  assert.equal(follow.hidden, true);
  reader.querySelector('.reader-body').dispatchEvent(new FakeEvent('wheel'));
  audio[0].currentTime = Number(second.dataset.start) + 0.5;
  audio[0].emit('timeupdate');
  assert.deepEqual(scrolled, [first.dataset.start], 'no scroll once the user has scrolled away');
  assert.equal(follow.hidden, false);
  follow.click();
  assert.deepEqual(scrolled, [first.dataset.start, second.dataset.start]);
  audio[0].currentTime = Number(third.dataset.start) + 0.5;
  audio[0].emit('timeupdate');
  assert.deepEqual(scrolled.slice(-1), [third.dataset.start]);
  assert.equal(follow.hidden, true);
});

test('before anything has played, no line shows as being spoken (a browser reports 0:00 as a file loads)', async () => {
  const { reader, audio } = await openReader({ hash: '#/rec/111' });
  audio[0].emit('timeupdate');
  assert.equal(reader.querySelectorAll('.piece[data-playing]').length, 0);
  reader.querySelector('.player-play').click();
  audio[0].emit('timeupdate');
  assert.equal(reader.querySelectorAll('.piece[data-playing]').length, 1);
});

test('L17\'s form of a search passage\'s route, #/rec/<id>/<segment_id>:<start_s>, opens the reader at that line, the colon written raw or encoded', async () => {
  const { createFakeCore } = await import('../../testing/fake-core.js');
  const found = await createFakeCore({ schedule: fn => fn() }).call('library.search', { text: 'lentil' });
  const recording = found.days[0].recordings[0];
  const { line } = recording.passages[recording.passages.length - 1];
  const name = `${line.segment_id}:${line.start_s}`;
  for (const hash of [`#/rec/${recording.id}/${name}`, `#/rec/${recording.id}/${encodeURIComponent(name)}`]) {
    const { reader, app } = await openReader({ hash });
    assert.deepEqual(app.router.current(), { name: 'reader', id: recording.id, line: name }, hash);
    const marked = [...reader.querySelectorAll('[data-marked]')];
    assert.ok(marked.length > 0, `${hash}: a line is marked`);
    assert.ok(marked.every(piece => piece.dataset.line === name), hash);
    assert.equal(marked.map(piece => piece.textContent).join(' '), line.text);
  }
});

// Recording 111 with its last part's file not kept yet, until `kept.all`: then library_changed
// brings the list of three (AUD-2: a part's file is added as its audio is kept).
function keptLater() {
  const kept = { all: false };
  const cut = files => files.filter(file => file.segment_id !== 1113);
  const wrap = core => ({ ...core, async call(method, params) {
    const answer = await core.call(method, params);
    if (kept.all) return answer;
    if (method === 'library.recording' && params?.id === 111) return { ...answer, audio: { ...answer.audio, files: cut(answer.audio.files) } };
    if (method === 'library.audio' && params?.session_id === 111) return { ...answer, files: cut(answer.files) };
    return answer;
  } });
  return { kept, wrap };
}
async function keepAll({ kept }, { core, settle }) {
  kept.all = true;
  await core.call('library.retry_summary', { id: 102 });   // pushes library_changed
  await settle();
}

test('a new kept file while it plays keeps the player playing where it was, at its speed, still following or not (AUD-3)', async () => {
  const later = keptLater();
  const kit = await openReader({ hash: '#/rec/111', wrap: later.wrap });
  const { reader, audio } = kit;
  reader.querySelector('.player-play').click();
  select(reader.querySelector('.player-speed'), '1.5');
  const scrubber = reader.querySelector('.player-scrubber');
  scrubber.value = '300';
  scrubber.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  reader.querySelector('.reader-body').dispatchEvent(new FakeEvent('wheel'));   // the user scrolled away
  await keepAll(later, kit);
  assert.ok(audio.length > 2, 'a new player for the new list of files');
  assert.match(reader.querySelector('.player-time').textContent, /^5:00 \//);
  const sounding = audio.filter(one => !one.paused);
  assert.equal(sounding.length, 1, 'one element playing');
  assert.equal(sounding[0].playbackRate, 1.5);
  assert.equal(sounding[0].currentTime, 300);
  assert.equal(reader.querySelector('.player-speed').value, '1.5', 'the speed control shows the speed');
  assert.equal(reader.querySelector('.player-follow').hidden, false, 'still not following');
});

test('a new kept file while it is paused keeps it paused where it was', async () => {
  const later = keptLater();
  const kit = await openReader({ hash: '#/rec/111', wrap: later.wrap });
  const { reader, audio } = kit;
  reader.querySelector('.player-play').click();
  const scrubber = reader.querySelector('.player-scrubber');
  scrubber.value = '300';
  scrubber.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  reader.querySelector('.player-play').click();
  await keepAll(later, kit);
  assert.ok(audio.length > 2, 'a new player for the new list of files');
  assert.match(reader.querySelector('.player-time').textContent, /^5:00 \//);
  assert.equal(playing(audio), null, 'still paused');
  assert.equal(reader.querySelector('.player-play').getAttribute('aria-label'), 'Play');
});

// What the player in view shows, and which elements sound and hold files.
function shows(reader, audio) {
  return {
    time: reader.querySelector('.player-time').textContent,
    button: reader.querySelector('.player-play').getAttribute('aria-label'),
    scrubber: reader.querySelector('.player-scrubber').value,
    error: reader.querySelector('.player-error').hidden,
    spoken: [...reader.querySelectorAll('.piece[data-playing]')].map(piece => piece.dataset.line),
    sources: audio.map(one => one.src),
    sounding: audio.filter(one => !one.paused).length,
  };
}
// Late events of a replaced player's elements, as a browser may still deliver them (queued
// before the element was paused and emptied).
function lateEvents(elements) {
  for (const element of elements) {
    element.currentTime = 1000;
    for (const type of ['playing', 'timeupdate', 'ended', 'timeupdate']) element.emit(type);
  }
}

test('after a new list of kept files, the old player\'s late events leave the new player as it was: time, play state, spoken line', async () => {
  const later = keptLater();
  const kit = await openReader({ hash: '#/rec/111', wrap: later.wrap });
  const { reader, audio } = kit;
  [...reader.querySelectorAll('.piece')].find(piece => Number(piece.dataset.start) > 60 && Number(piece.dataset.start) < 1700).click();
  const old = audio.slice(0, 2);
  await keepAll(later, kit);
  assert.ok(audio.length > 2, 'a new player for the new list of files');
  const before = shows(reader, audio);
  assert.equal(before.spoken.length, 1, 'a line is being spoken');
  assert.equal(before.button, 'Pause');
  lateEvents(old);
  await kit.settle();
  assert.deepEqual(shows(reader, audio), before);
});

test('after opening another recording, the first one\'s late audio events leave the new player as it was', async () => {
  const kit = await openReader({ hash: '#/rec/111' });
  const { reader, audio, app } = kit;
  [...reader.querySelectorAll('.piece')].find(piece => Number(piece.dataset.start) > 60).click();
  const old = audio.slice(0, 2);
  app.router.navigate({ name: 'reader', id: 101, line: null });
  await kit.settle();
  assert.ok(audio.length > 2, 'a player for the second recording');
  const before = shows(reader, audio);
  lateEvents(old);
  await kit.settle();
  assert.deepEqual(shows(reader, audio), before);
});
