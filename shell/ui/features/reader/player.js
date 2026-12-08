// The player's controls (UI-6): play and pause, back and forward 15 seconds, the time, a
// scrubber, the speed, a line when the audio cannot be played, and "Follow the spoken line"
// when the user has scrolled away while it plays. `mountPlayer({ doc, h, t, timeline, onFollow })`
// returns `{ element, update(state), setFollowing(on) }`; the reader calls `update` with each
// state of the timeline (timeline.js), and the speed control shows the state's speed (so a
// player built at a speed shows it). `data-first-play-ms` holds the first play's time (AUD-3).
import { clock } from './dates.js';
import { svgIcon } from '../../ui/dom.js';

export const SPEEDS = Object.freeze([0.75, 1, 1.25, 1.5, 2]);
const SKIP_S = 15;

export function mountPlayer({ doc, h, t, timeline, onFollow }) {
  const icon = name => svgIcon(doc, name);
  const labelled = (element, label) => { element.setAttribute('aria-label', label); element.setAttribute('title', label); return element; };
  const play = labelled(h('button', { type: 'button', class: 'icon-button player-play' }, icon('play')), t('play'));
  const back = labelled(h('button', { type: 'button', class: 'icon-button player-back' }, icon('skipBack')), t('back15'));
  const forward = labelled(h('button', { type: 'button', class: 'icon-button player-forward' }, icon('skipForward')), t('forward15'));
  const time = h('span', { class: 'player-time', 'aria-live': 'off' });
  const scrubber = h('input', { type: 'range', class: 'player-scrubber', min: 0, step: 1, 'aria-label': t('position') });
  const speed = h('select', { class: 'player-speed', 'aria-label': t('speed'), title: t('speed') },
    SPEEDS.map(rate => h('option', { value: rate, selected: rate === 1 }, t('rate', { rate }))));
  const follow = h('button', { type: 'button', class: 'button player-follow', hidden: true }, icon('follow'), t('follow'));
  const error = h('p', { class: 'player-error', role: 'status', hidden: true }, t('unplayable'));
  const element = h('div', { class: 'player', role: 'group', 'aria-label': t('player') },
    h('div', { class: 'player-controls' }, back, play, forward, time, scrubber, speed),
    follow, error);

  let dragging = false;
  let playing = false;
  let following = true;
  play.addEventListener('click', () => timeline.toggle());
  back.addEventListener('click', () => timeline.skip(-SKIP_S));
  forward.addEventListener('click', () => timeline.skip(SKIP_S));
  scrubber.addEventListener('pointerdown', () => { dragging = true; });
  scrubber.addEventListener('input', () => timeline.seek(Number(scrubber.value)));
  scrubber.addEventListener('change', () => { dragging = false; });
  speed.addEventListener('change', () => timeline.setRate(Number(speed.value)));
  follow.addEventListener('click', () => onFollow());

  function update(state) {
    playing = state.playing;
    play.replaceChildren(icon(state.playing ? 'pause' : 'play'));
    labelled(play, state.playing ? t('pause') : t('play'));
    time.textContent = `${clock(state.position)} / ${clock(state.duration)}`;
    scrubber.setAttribute('max', String(Math.ceil(state.duration)));
    scrubber.setAttribute('aria-valuetext', t('positionOf', { position: clock(state.position), duration: clock(state.duration) }));
    if (!dragging) scrubber.value = String(Math.floor(state.position));
    if (speed.value !== String(state.rate)) speed.value = String(state.rate);
    error.hidden = state.error === null;
    if (state.firstPlayMs !== undefined) element.dataset.firstPlayMs = String(Math.round(state.firstPlayMs));
    follow.hidden = following || !playing;
  }
  update(timeline.state());

  return {
    element,
    update,
    setFollowing(on) { following = on; follow.hidden = following || !playing; },
  };
}
