import test from 'node:test';
import assert from 'node:assert/strict';
import { createTimeline } from './timeline.js';
import { fakeWindow } from './test-kit.mjs';

// Three kept parts on the session clock; between the second and third, 50 seconds with no
// file (a part whose audio was not kept keeps its place on the clock, audio_store/playback.py).
const FILES = [
  { segment_id: 1, path: '/home/kept/1.m4a', start_s: 0, duration_s: 100 },
  { segment_id: 2, path: '/home/kept/2.m4a', start_s: 100, duration_s: 100 },
  { segment_id: 3, path: '/home/kept/3.m4a', start_s: 250, duration_s: 100 },
];
const url = path => `asset:${path}`;

function make(files = FILES, duration_s = 350) {
  const win = fakeWindow();
  const changes = [];
  const timeline = createTimeline({ files, duration_s, url, makeAudio: win.makeAudio, now: win.performance.now, onChange: state => changes.push(state) });
  const [a, b] = win.audio;
  const playing = () => win.audio.find(one => !one.paused) ?? null;
  return { timeline, win, a, b, changes, playing, state: () => timeline.state() };
}
const settle = () => new Promise(done => setImmediate(done));

test('on open the first file is loaded and the next one is loaded ahead, in a second element', () => {
  const { a, b, state } = make();
  assert.equal(a.src, 'asset:/home/kept/1.m4a');
  assert.equal(b.src, 'asset:/home/kept/2.m4a');
  assert.deepEqual([a.preload, b.preload], ['auto', 'auto']);
  assert.deepEqual({ ...state(), firstPlayMs: undefined }, { playing: false, position: 0, duration: 350, rate: 1, error: null, firstPlayMs: undefined });
});

test('the first play is timed from the request to the sound starting (AUD-3: within 1 second)', async () => {
  const { timeline, a, win, state } = make();
  win.clock.now = 1000;
  timeline.play();
  win.clock.now = 1180;
  a.emit('playing');
  assert.equal(state().playing, true);
  assert.equal(state().firstPlayMs, 180);
  timeline.pause();
  win.clock.now = 5000;
  timeline.play();
  win.clock.now = 5900;
  a.emit('playing');
  assert.equal(state().firstPlayMs, 180, 'only the first play counts');
});

test('the position runs on the session clock, and at a file\'s end the next one plays at once from the element that loaded it', async () => {
  const { timeline, a, b, playing, state, win } = make();
  timeline.play();
  a.currentTime = 40;
  a.emit('timeupdate');
  assert.equal(state().position, 40);
  a.emit('ended');
  assert.equal(playing(), b);
  b.currentTime = 5;
  b.emit('timeupdate');
  assert.equal(state().position, 105);
  assert.equal(a.src, 'asset:/home/kept/3.m4a', 'the first element now loads the file after');
  assert.equal(win.audio.length, 2, 'two elements, used in turn');
});

test('across a stretch with no file the timeline jumps to the next file, as one timeline (SAT-9)', async () => {
  const { timeline, a, b, playing, state } = make();
  timeline.play();
  a.emit('ended');
  b.currentTime = 100;
  b.emit('ended');
  assert.equal(playing()?.src, 'asset:/home/kept/3.m4a');
  playing().currentTime = 0;
  playing().emit('timeupdate');
  assert.equal(state().position, 250);
});

test('a seek on the session clock picks the file and its offset; into a stretch with no file it goes to the next file', () => {
  const { timeline, win, state } = make();
  timeline.seek(275.5);
  const holder = win.audio.find(one => one.src === 'asset:/home/kept/3.m4a');
  assert.ok(holder);
  assert.equal(holder.currentTime, 25.5);
  assert.equal(state().position, 275.5);
  timeline.seek(220);
  assert.equal(state().position, 250);
  assert.equal(win.audio.find(one => one.src === 'asset:/home/kept/3.m4a').currentTime, 0);
  timeline.seek(150);
  assert.equal(win.audio.find(one => one.src === 'asset:/home/kept/2.m4a').currentTime, 50);
  assert.ok(win.audio.length <= 2);
});

test('a seek while playing keeps playing from the new place; back and forward 15 seconds stop at the ends', () => {
  const { timeline, playing, state } = make();
  timeline.play();
  timeline.seek(180);
  assert.equal(playing()?.src, 'asset:/home/kept/2.m4a');
  assert.equal(playing().currentTime, 80);
  timeline.skip(-15);
  assert.equal(state().position, 165);
  timeline.seek(5);
  timeline.skip(-15);
  assert.equal(state().position, 0);
  timeline.seek(340);
  timeline.skip(15);
  assert.equal(state().playing, false);
  assert.equal(state().position, 350);
});

test('the speed applies to both elements and survives a new file (playbackRate resets on load to defaultPlaybackRate)', () => {
  const { timeline, a, b, state } = make();
  timeline.setRate(1.5);
  assert.deepEqual([a.playbackRate, a.defaultPlaybackRate, b.playbackRate, b.defaultPlaybackRate], [1.5, 1.5, 1.5, 1.5]);
  assert.equal(state().rate, 1.5);
});

test('play at the end starts again from the beginning', () => {
  const { timeline, playing, state } = make();
  timeline.seek(350);
  timeline.play();
  assert.equal(state().position, 0);
  assert.equal(playing()?.src, 'asset:/home/kept/1.m4a');
});

test('audio that cannot be played (a refused play, an element error) stops the player and says so', async () => {
  const refused = make();
  refused.a.refuse = new Error('NotSupportedError');
  refused.timeline.play();
  await settle();
  assert.deepEqual([refused.state().playing, refused.state().error], [false, 'unplayable']);
  const broken = make();
  broken.timeline.play();
  broken.a.emit('error');
  assert.deepEqual([broken.state().playing, broken.state().error], [false, 'unplayable']);
});

test('a pause before the first sound is not an error: the play it interrupts is let go (AbortError)', async () => {
  const { timeline, a, b, state } = make();
  a.hold = b.hold = true;
  timeline.play();
  timeline.pause();
  await settle();
  assert.deepEqual([state().playing, state().error], [false, null]);
});

test('a seek before the first sound into a file not loaded ahead plays from there: the play the new file interrupts is not an error', async () => {
  const { timeline, a, b, state, playing } = make();
  a.hold = b.hold = true;
  timeline.play();
  const asked = a.plays + b.plays;
  timeline.seek(275.5);
  await settle();
  assert.deepEqual([state().playing, state().error], [true, null]);
  assert.equal(playing()?.src, 'asset:/home/kept/3.m4a', 'the element holding the new file is playing');
  assert.equal(a.plays + b.plays, asked + 1, 'it was asked to play');
  playing().emit('playing');
  await settle();
  assert.deepEqual([state().playing, state().error], [true, null]);
});

test('a recording with one file loads no second element ahead; destroy stops and lets go of both', () => {
  const one = make([FILES[0]], 100);
  assert.equal(one.b.src, '');
  one.timeline.play();
  one.timeline.destroy();
  assert.equal(one.a.paused, true);
  assert.deepEqual([one.a.src, one.a.removed], ['', true]);
});

test('a destroyed timeline lets go of its elements\' late events: no change is reported, no file is loaded again, nothing plays', async () => {
  const { timeline, a, b, changes, playing } = make();
  timeline.play();
  a.emit('playing');
  a.currentTime = 40;
  a.emit('timeupdate');
  timeline.destroy();
  const reported = changes.length;
  const loads = [a.loads, b.loads];
  for (const element of [a, b]) {
    element.currentTime = 60;
    for (const type of ['playing', 'timeupdate', 'ended', 'error', 'timeupdate']) element.emit(type);
  }
  await settle();
  assert.equal(changes.length, reported, 'no change reported after destroy');
  assert.deepEqual([a.src, b.src], ['', ''], 'no file put back');
  assert.deepEqual([a.loads, b.loads], loads, 'no file loaded again');
  assert.equal(playing(), null);
});

test('a play refused after the timeline is destroyed is not reported', async () => {
  const { timeline, a, changes } = make();
  a.refuse = new Error('NotSupportedError');
  timeline.play();
  timeline.destroy();
  const reported = changes.length;
  await settle();
  assert.equal(changes.length, reported);
});

function trapPlay(element) {
  let rejectPlay;
  const orig = element.play.bind(element);
  element.play = () => {
    element.play = orig;
    element.paused = false;
    element.plays += 1;
    return new Promise((_resolve, reject) => { rejectPlay = reject; });
  };
  return error => rejectPlay(error);
}

test('a stale play rejection from a replaced slot leaves the new file playing (FIN2-1)', async () => {
  const { timeline, a, b, state, playing } = make();
  const rejectFirst = trapPlay(a);
  timeline.play();
  timeline.seek(150);
  rejectFirst(new Error('NotSupportedError'));
  await settle();
  assert.deepEqual([state().playing, state().error], [true, null]);
  assert.equal(playing(), b);
  assert.equal(b.src, 'asset:/home/kept/2.m4a');
});

test('a stale play rejection after loading another file into the same slot leaves playback running (FIN2-1)', async () => {
  const { timeline, a, state, playing } = make();
  const rejectFirst = trapPlay(a);
  timeline.play();
  timeline.seek(275.5);
  rejectFirst(new Error('NotSupportedError'));
  await settle();
  assert.deepEqual([state().playing, state().error], [true, null]);
  assert.equal(playing(), a);
  assert.equal(a.src, 'asset:/home/kept/3.m4a');
});

test('a stale play rejection after seeking away and back to the same file leaves the new play running (FIN2-1)', async () => {
  const { timeline, a, state, playing } = make();
  const rejectFirst = trapPlay(a);
  timeline.play();
  timeline.seek(275.5);
  timeline.seek(10);
  rejectFirst(new Error('NotSupportedError'));
  await settle();
  assert.deepEqual([state().playing, state().error], [true, null]);
  assert.equal(playing(), a);
  assert.equal(a.src, 'asset:/home/kept/1.m4a');
});

test('a play rejection for the current slot and file still marks the player unplayable (FIN2-1)', async () => {
  const { timeline, a, state } = make();
  const rejectCurrent = trapPlay(a);
  timeline.play();
  rejectCurrent(new Error('NotSupportedError'));
  await settle();
  assert.deepEqual([state().playing, state().error, a.paused], [false, 'unplayable', true]);
});

test('a play rejection when advancing to the next file marks the player unplayable even after preloading ahead', async () => {
  const { timeline, a, b, state } = make();
  b.refuse = new Error('NotSupportedError');
  timeline.play();
  a.emit('ended');
  await settle();
  assert.deepEqual([state().playing, state().error, b.paused], [false, 'unplayable', true]);
});
