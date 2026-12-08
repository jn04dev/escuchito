// For this feature's tests only: the shell started in a fake window over the fake core
// (testing/shell-window.js), with this feature's People and Voices to name mounted in their
// slots, a stand-in for the reader that mounts the speaker row of one recording, and a fake
// clip player at the media boundary.
//
//   const { doc, core, app, settle, openRow, player } = await startSpeakers({ settings: { suggest_names: true } });
//   const { host, region } = await openRow(101);
import { startInFakeWindow } from '../../testing/shell-window.js';
import * as speakers from './speakers.js';
import { setClipPlayer } from './session.js';

// A clip player that plays nothing: it records what was asked, and a test ends a clip or fails it.
export function fakePlayer() {
  const played = [];
  let current = null;
  return {
    played,
    play(path, onState) {
      current?.onState('idle');
      current = { path, onState };
      played.push(path);
      onState('playing');
    },
    stop() { const was = current; current = null; was?.onState('idle'); },
    playing: () => current?.path ?? null,
    end() { this.stop(); },
    fail() { const was = current; current = null; was?.onState('failed'); },
  };
}

export async function startSpeakers({ settings = {}, state = [], core = {}, hash = '', home = true } = {}) {
  const overrides = home ? { speakers: { mountPeople: speakers.mountPeople, mountVoices: speakers.mountVoices } } : undefined;
  const started = await startInFakeWindow({ core: { settings, state, ...core }, hash, overrides });
  const player = fakePlayer();
  setClipPlayer(started.app, player);
  async function openRow(id, { recording } = {}) {
    const view = recording ?? await started.core.call('library.recording', { id });
    const host = started.doc.createElement('div');
    started.doc.body.append(host);
    const region = speakers.mountSpeakerRow(host, started.app, view);
    await started.settle();
    return { host, region, recording: view };
  }
  return { ...started, player, openRow };
}

// The text an element shows, its runs of white space made one space.
export const text = element => (element?.textContent ?? '').replace(/\s+/g, ' ').trim();
