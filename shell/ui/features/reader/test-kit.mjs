// For the reader's and the export sheet's tests only (no screen loads it): the shell started
// in the fake window over the fake core (testing/shell-window.js) with the reader mounted for
// real, and a fake of what the reader takes from the browser window: audio elements, the
// clipboard, the asset protocol's URLs and a clock.
//
//   const kit = await openReader({ hash: '#/rec/101' });
//   kit.reader (the reader's layer), kit.audio (every audio element made), kit.copied
import { startInFakeWindow } from '../../testing/shell-window.js';
import { mountReader } from './reader.js';

// An audio element as the player uses one: `src`, `currentTime`, `playbackRate`, `paused`,
// `play()` (a promise; `playing` follows) and `pause()`, and the events it listens to.
// `emit(type)` fires one; `refuse` makes the next play() reject, as a refused source does.
// `hold` keeps each play() pending until `playing` is emitted, and pause() or load() then
// rejects it with an AbortError, as the HTML standard has a browser do with a play that has
// not started yet (the first sound can take most of a second).
export class FakeAudio {
  constructor(clock) {
    this.clock = clock;
    this.listeners = new Map();
    Object.assign(this, { src: '', preload: '', currentTime: 0, playbackRate: 1, paused: true, refuse: null, loads: 0, removed: false, hold: false, plays: 0 });
    this.pending = [];
  }
  addEventListener(type, fn) { if (!this.listeners.has(type)) this.listeners.set(type, new Set()); this.listeners.get(type).add(fn); }
  removeEventListener(type, fn) { this.listeners.get(type)?.delete(fn); }
  emit(type) {
    if (type === 'playing') for (const { resolve } of this.pending.splice(0)) resolve();
    for (const fn of [...(this.listeners.get(type) ?? [])]) fn({ type, target: this });
  }
  abortPlays() { for (const { reject } of this.pending.splice(0)) reject(new DOMException('The play() request was interrupted.', 'AbortError')); }
  load() {
    this.loads += 1;
    if (this.hold) { this.paused = true; this.abortPlays(); }
  }
  removeAttribute(name) { if (name === 'src') { this.src = ''; this.removed = true; } }
  play() {
    if (this.refuse) { const error = this.refuse; this.refuse = null; return Promise.reject(error); }
    this.paused = false;
    this.plays += 1;
    if (!this.hold) return Promise.resolve();
    return new Promise((resolve, reject) => { this.pending.push({ resolve, reject }); });
  }
  pause() {
    if (!this.paused) { this.paused = true; this.emit('pause'); }
    this.abortPlays();
  }
}

export function fakeWindow({ clipboard = true, assets = true } = {}) {
  const clock = { now: 0 };
  const copied = [];
  const audio = [];
  const win = {
    copied, audio, clock,
    performance: { now: () => clock.now },
    navigator: clipboard ? { clipboard: { writeText: async text => { copied.push(text); } } } : {},
    __TAURI__: assets ? { core: { convertFileSrc: path => `http://asset.localhost/${encodeURIComponent(path)}` } } : {},
    getSelection: () => null,
    makeAudio: () => { const one = new FakeAudio(clock); audio.push(one); return one; },
  };
  return win;
}

// The shell with the real reader; every other feature is the shell-window's spy.
export async function openReader({ hash = '', core = {}, fakeCore = null, wrap, window = fakeWindow(), speakers, exportSheet, overrides = {} } = {}) {
  const regions = [];
  const kit = await startInFakeWindow({
    core, fakeCore, hash, wrap,
    overrides: {
      ...overrides,
      reader: { mountReader: (host, app) => { const region = mountReader(host, app, { window, makeAudio: window.makeAudio, speakers, exportSheet }); regions.push(region); return region; } },
    },
  });
  const reader = kit.doc.querySelector('[data-slot="reader"]');
  const text = selector => [...reader.querySelectorAll(selector)].map(node => node.textContent);
  return { ...kit, reader, text, window, audio: window.audio, copied: window.copied, regions };
}

// `wrap` for openReader: every call the front end makes, kept in `calls` as [method, params].
export function recordCalls(calls) {
  return core => ({ ...core, call: (method, params) => { calls.push([method, params]); return core.call(method, params); } });
}
