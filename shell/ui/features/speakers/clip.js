// A speaker's five-second clip (SPK-5): the button that plays it, and the window's clip player.
// A clip is an .m4a under <home>/clips/, played through Tauri's asset protocol, which the shell
// grants for that folder (L15, src-tauri/src/asset_scope.rs). One clip plays at a time; every
// button showing a clip shows whether it is playing, a button drawn again included.
import { sessionFor } from './session.js';
import { svgIcon } from '../../ui/dom.js';
import { speakerName } from './words.js';

// The asset URL of a file, as the webview's Tauri global makes it; null without the bridge.
const assetUrl = path => globalThis.__TAURI__?.core?.convertFileSrc?.(path) ?? null;

// `play(path, onState)` stops any clip playing (its `onState('idle')`), then plays this one:
// `onState` hears 'playing', then 'idle' when it ends or is stopped, or 'failed' when it cannot
// be played. `playing()` is the path playing now, or null.
export function createClipPlayer({ doc, toUrl = assetUrl, makeAudio = () => doc.createElement('audio') }) {
  let current = null;
  function finish(entry, state) {
    if (current !== entry) return;
    current = null;
    entry.onState(state);
  }
  function stop() {
    const entry = current;
    if (!entry) return;
    entry.audio?.pause?.();
    finish(entry, 'idle');
  }
  function play(path, onState) {
    stop();
    const url = toUrl(path);
    const entry = { path, onState, audio: url ? makeAudio() : null };
    current = entry;
    if (!entry.audio) { finish(entry, 'failed'); return; }
    entry.audio.addEventListener('ended', () => finish(entry, 'idle'));
    entry.audio.addEventListener('error', () => finish(entry, 'failed'));
    entry.audio.src = url;
    onState('playing');
    Promise.resolve().then(() => entry.audio.play()).catch(() => finish(entry, 'failed'));
  }
  return { play, stop, playing: () => current?.path ?? null };
}

function clipsOf(app) {
  const session = sessionFor(app);
  session.player ??= createClipPlayer({ doc: app.doc });
  return session;
}

// Every clip button of `path` still in the document hears its state; the rest are let go.
function tell(app, path, playing) {
  const { clipButtons } = clipsOf(app);
  const shown = [...(clipButtons.get(path) ?? [])].filter(entry => app.doc.contains(entry.button));
  clipButtons.set(path, new Set(shown));
  for (const entry of shown) entry.show(playing);
}

// Lets go of every clip button no longer in the document, and stops a clip no button shows any
// more (its chip merged away, its row or card gone), since its Stop went with it. A view calls
// it once it has drawn (in the document) and once it has unmounted, so a window open all day
// keeps no old ones.
export function settleClips(app) {
  const { clipButtons, player } = clipsOf(app);
  for (const [path, entries] of clipButtons) {
    for (const entry of [...entries]) if (!app.doc.contains(entry.button)) entries.delete(entry);
    if (!entries.size) clipButtons.delete(path);
  }
  const playing = player.playing();
  if (playing !== null && !clipButtons.has(playing)) player.stop();
}

// The clip button of one speaker (`clip` its path or null, `name` and `label` as the core
// gives them). A speaker with no clip gets a disabled button.
export function clipButton(app, speaker) {
  const t = app.i18n.forModule('speakers');
  const who = speakerName(speaker, t);
  const button = app.h('button', { type: 'button', class: 'icon-button clip-button', 'aria-pressed': 'false', dataset: speaker.id == null ? {} : { focusKey: `clip:${speaker.id}` } });
  const label = text => { button.setAttribute('aria-label', text); button.setAttribute('title', text); };
  const show = playing => {
    button.setAttribute('aria-pressed', String(playing));
    label(playing ? t('stopClip', { speaker: who }) : t('playClip', { speaker: who }));
    button.replaceChildren(svgIcon(app.doc, playing ? 'stop' : 'play'));
  };
  const path = speaker.clip;
  if (!path) {
    button.disabled = true;
    button.removeAttribute('aria-pressed');
    label(t('noClip', { speaker: who }));
    button.replaceChildren(svgIcon(app.doc, 'play'));
    return button;
  }
  const session = clipsOf(app);
  if (!session.clipButtons.has(path)) session.clipButtons.set(path, new Set());
  session.clipButtons.get(path).add({ button, show });
  show(session.player.playing() === path);
  button.addEventListener('click', () => {
    const { player } = clipsOf(app);
    if (player.playing() === path) { player.stop(); return; }
    player.play(path, state => {
      tell(app, path, state === 'playing');
      if (state === 'failed') app.toast(t('clipFailed', { speaker: who }), { kind: 'error' });
    });
  });
  return button;
}
