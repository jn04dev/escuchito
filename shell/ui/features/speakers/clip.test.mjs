import test from 'node:test';
import assert from 'node:assert/strict';
import { createClipPlayer } from './clip.js';

// An audio element at the media boundary: it plays when asked (or refuses), and a test ends it.
function fakeAudio({ refuse = false } = {}) {
  const listeners = {};
  const audio = {
    src: '', paused: true, plays: 0,
    addEventListener: (type, fn) => { listeners[type] = fn; },
    play() { audio.plays += 1; if (refuse) return Promise.reject(new Error('NotAllowedError')); audio.paused = false; return Promise.resolve(); },
    pause() { audio.paused = true; },
    fire: type => listeners[type]?.(),
  };
  return audio;
}
const turn = () => new Promise(done => setImmediate(done));

test('a clip plays from its asset URL and is idle again when it ends', async () => {
  const made = [];
  const player = createClipPlayer({ toUrl: path => `asset://localhost/${encodeURIComponent(path)}`, makeAudio: () => { const a = fakeAudio(); made.push(a); return a; } });
  const states = [];
  player.play('/home/clips/7.m4a', state => states.push(state));
  await turn();
  assert.equal(made[0].src, 'asset://localhost/%2Fhome%2Fclips%2F7.m4a');
  assert.equal(made[0].plays, 1);
  assert.equal(player.playing(), '/home/clips/7.m4a');
  made[0].fire('ended');
  assert.deepEqual(states, ['playing', 'idle']);
  assert.equal(player.playing(), null);
});

test('playing a second clip stops the first; stop pauses the one playing', async () => {
  const made = [];
  const player = createClipPlayer({ toUrl: path => path, makeAudio: () => { const a = fakeAudio(); made.push(a); return a; } });
  const first = [];
  const second = [];
  player.play('a.m4a', state => first.push(state));
  await turn();
  player.play('b.m4a', state => second.push(state));
  await turn();
  assert.deepEqual(first, ['playing', 'idle']);
  assert.equal(made[0].paused, true);
  assert.equal(player.playing(), 'b.m4a');
  player.stop();
  assert.deepEqual(second, ['playing', 'idle']);
  assert.equal(made[1].paused, true);
  made[0].fire('ended');
  assert.deepEqual(first, ['playing', 'idle'], 'a stopped clip\'s late end is not heard again');
});

test('a clip fails when the webview refuses to play it, when its file cannot load, or with no asset URL', async () => {
  for (const [name, options] of [['refused', { refuse: true }], ['load error', {}]]) {
    const made = [];
    const player = createClipPlayer({ toUrl: path => path, makeAudio: () => { const a = fakeAudio(options); made.push(a); return a; } });
    const states = [];
    player.play('a.m4a', state => states.push(state));
    if (name === 'load error') made[0].fire('error');
    await turn();
    assert.deepEqual(states, ['playing', 'failed'], name);
    assert.equal(player.playing(), null, name);
  }
  const states = [];
  createClipPlayer({ toUrl: () => null, makeAudio: () => assert.fail('no element without a URL') }).play('a.m4a', state => states.push(state));
  assert.deepEqual(states, ['failed']);
});

test('without arguments the URL comes from the webview\'s Tauri global (the asset protocol, L15)', async () => {
  const made = [];
  globalThis.__TAURI__ = { core: { convertFileSrc: path => `asset://localhost/${encodeURIComponent(path)}` } };
  try {
    const player = createClipPlayer({ makeAudio: () => { const a = fakeAudio(); made.push(a); return a; } });
    player.play('/h/clips/1.m4a', () => {});
    await turn();
    assert.equal(made[0].src, 'asset://localhost/%2Fh%2Fclips%2F1.m4a');
  } finally {
    delete globalThis.__TAURI__;
  }
});
