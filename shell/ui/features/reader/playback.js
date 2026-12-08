// Where the reader stands in a recording's audio and text (UI-5, UI-6, AUD-3, AUD-4): the
// player, the line being spoken and the line the recording was opened at.
//
//   createPlayback({ app, env, doc, h, t, makeAudio, host, transcript, body })
//     host        where the player's controls go; transcript, body: the reader's text and
//                 its scrolling part
//   open(recording, line, { resume })   a recording with a player (`audio.player`) gets one:
//                           the files `library.audio` gives, through the asset protocol (the
//                           shell's convertFileSrc), standing at `line` if it was opened at one;
//                           with `resume` (where() of the player it replaces), at that position
//                           and speed, playing if it was, and following the spoken line or not
//                           as before
//   where()                 the player's { position, playing, rate }, or null with no player
//   drop()                  stop and let go of the player
//   drawn({ line, scroll })  after the transcript is drawn: mark `line` (scrolled to it on
//                           open) and the line being spoken
//   goTo(line)              the route names another line of the same recording
//   playFrom(seconds), toggle() (false when there is no player), has()
//
// The line being spoken is marked `data-playing` (once the timeline has played or stands past
// its start, not at 0:00 before any play) and kept in view while it plays, until the
// user scrolls the reader; "Follow the spoken line" (player.js), or playing from a line, brings
// it back. A click on a line plays from it, unless the user is selecting text. Only the player
// in place shows a timeline's changes: a replaced one's are let go.
import { parseLineKey } from './turns.js';
import { createTimeline } from './timeline.js';
import { mountPlayer } from './player.js';

export function createPlayback({ app, env, doc, h, t, makeAudio, host, transcript, body }) {
  let player = null;   // { timeline, view }
  let playingPiece = null;
  let following = true;
  let opened = 0;      // each open and drop, so a late library.audio is dropped

  const pieces = () => [...transcript.querySelectorAll('.piece')];
  const scrollOptions = () => ({ block: 'center', behavior: env.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches ? 'auto' : 'smooth' });

  function setFollowing(on) {
    following = on;
    player?.view.setFollowing(on);
  }

  function highlight({ playing, position }) {
    const now = !playing && position <= 0 ? null : pieces().filter(piece => Number(piece.dataset.start) <= position && position < Number(piece.dataset.end)).pop() ?? null;
    if (now === playingPiece) return;
    playingPiece?.removeAttribute('data-playing');
    playingPiece = now;
    if (!now) return;
    now.setAttribute('data-playing', '');
    if (following && playing) now.scrollIntoView?.(scrollOptions());
  }

  function lineStart(line) {
    const at = parseLineKey(line);
    return at && pieces().some(piece => piece.dataset.line === line) ? at.start_s : null;
  }

  function mark(line, { scroll = false } = {}) {
    for (const piece of transcript.querySelectorAll('[data-marked]')) piece.removeAttribute('data-marked');
    if (!line) return;
    const found = pieces().filter(piece => piece.dataset.line === line);
    for (const piece of found) piece.setAttribute('data-marked', '');
    if (scroll) found[0]?.scrollIntoView?.({ block: 'center' });
  }

  function playFrom(seconds) {
    if (!player) return;
    setFollowing(true);
    player.timeline.seek(seconds);
    player.timeline.play();
  }

  transcript.addEventListener('click', event => {
    const piece = event.target?.closest?.('.piece');
    if (!piece || !player) return;
    const selection = env.getSelection?.();
    if (selection && !selection.isCollapsed) return;   // the user is selecting text, not playing
    playFrom(Number(piece.dataset.start));
  });
  for (const type of ['wheel', 'touchmove']) body.addEventListener(type, () => { if (player?.timeline.state().playing) setFollowing(false); });

  const playback = {
    async open(recording, line, { resume = null } = {}) {
      const ask = ++opened;
      const url = env.__TAURI__?.core?.convertFileSrc;
      if (!resume) setFollowing(true);
      if (!recording.audio?.player || typeof url !== 'function') return;
      let audio;
      try {
        audio = await app.call('library.audio', { session_id: recording.id });
      } catch {
        return;
      }
      if (ask !== opened) return;
      const timeline = createTimeline({ files: audio.files, duration_s: audio.duration_s, url: path => url(path), makeAudio,
        now: () => env.performance?.now?.() ?? Date.now(),
        onChange: state => { if (player?.timeline !== timeline) return; player.view.update(state); highlight(state); } });
      const view = mountPlayer({ doc, h, t, timeline, onFollow: () => { setFollowing(true); playingPiece?.scrollIntoView?.(scrollOptions()); } });
      player = { timeline, view };
      view.setFollowing(following);
      host.replaceChildren(view.element);
      if (resume) {
        timeline.setRate(resume.rate);
        timeline.seek(resume.position);
        if (resume.playing) timeline.play();
        return;
      }
      const at = lineStart(line);
      if (at !== null) timeline.seek(at);
    },
    where() {
      if (!player) return null;
      const { position, playing, rate } = player.timeline.state();
      return { position, playing, rate };
    },
    drop() {
      opened += 1;
      player?.timeline.destroy();
      player = null;
      playingPiece = null;
      host.replaceChildren();
    },
    drawn({ line, scroll = false }) {
      playingPiece = null;
      mark(line, { scroll });
      if (player) highlight(player.timeline.state());
    },
    goTo(line) {
      mark(line, { scroll: true });
      const at = lineStart(line);
      if (at !== null) player?.timeline.seek(at);
    },
    playFrom,
    toggle() {
      if (!player) return false;
      player.timeline.toggle();
      return true;
    },
    has: () => player !== null,
  };
  return playback;
}
