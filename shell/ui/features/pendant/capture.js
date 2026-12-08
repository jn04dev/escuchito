// The record control (UI-10): the Escuchito mark is the record button. At rest it records
// from the current source (settings.source, chosen beside it); while a recording is in
// progress it finishes it, and the foot shows the timer, the source, Pause or Resume, Marker
// and Finish, as 0.2.10's recording desk did (app.js `captureAction`, `elapsedSeconds`).
//
// The commands are 0.2.10's: Record and Resume send start_capture with the source; Pause sends
// stop_capture, which leaves the session open; Finish sends stop_capture and, only once that
// succeeded, end_session. One capture command runs at a time: a second press waits for none.
// Record and Resume ask setup.checkConsent first, the one owner of W16's rule.
import { brandMark } from '../../brand.js';
import { checkConsent } from '../setup/setup.js';
import { PendingCommand, SHELL_REPORTS, succeeded } from './commands.js';
import { openMenu } from './menu.js';
import { createRedraw } from './redraw.js';

const LIVE = new Set(['recording', 'paused']);

export const clock = seconds => {
  const n = Math.max(0, Math.round(Number(seconds) || 0));
  return `${Math.floor(n / 60)}:${String(n % 60).padStart(2, '0')}`;
};

// The seconds recorded in the open session: its parts so far, and the live part's run.
export function elapsed(status, startedHere) {
  const session = status?.session;
  const parts = Number(session?.duration_s) || 0;
  if (status?.state !== 'recording') return parts;
  const started = Date.parse(session?.capture_started_at || '') || startedHere;
  return parts + (started ? Math.max(0, (Date.now() - started) / 1000) : 0);
}

export function sourceWords(t, source) {
  return source === 'omi' ? t('sourceOmi') : t('sourceMic');
}

export function mountRecord(host, pendant) {
  const { app, t, commands } = pendant;
  const { h } = app;
  const element = h('div', { class: 'pendant-record', dataset: { record: '' } });
  host.append(element);
  const redraw = createRedraw(element);
  let ticking = null;
  let startedHere = 0;

  const error = message => app.toast(message, { kind: 'error' });

  // One command step; true when it succeeded. A refusal is the shell's toast (W33); a failed
  // result the shell reports is its toast too; anything else not done is said here.
  async function step(kind, payload = null) {
    let row;
    try {
      row = await commands.run(kind, payload);
    } catch (problem) {
      if (problem instanceof PendingCommand) error(t('commandPending'));
      return false;
    }
    if (succeeded(row)) return true;
    if (!SHELL_REPORTS.test(String(row.result ?? ''))) error(t('commandNotDone', { result: String(row.result ?? '') }));
    return false;
  }

  async function capture(action) {
    if (pendant.local.captureBusy) return;
    const status = pendant.status();
    if (!status || pendant.stopped()) return;
    const settings = status.settings ?? {};
    const live = LIVE.has(status.state);
    const source = status.session?.source || settings.source || 'mic';
    const finishing = action === 'finish' || (action === 'record' && live);
    const pausing = action === 'pause-resume' && status.state === 'recording';
    if (!finishing && !pausing && !checkConsent(app)) return;
    if (!live && action === 'record' && source === 'omi' && !status.device?.claimed) return error(t('pairNeeded'));
    pendant.set({ captureBusy: true });
    try {
      if (finishing) {
        if (await step('stop_capture')) await step('end_session');
      } else if (pausing) {
        await step('stop_capture');
      } else if (await step('start_capture', { source })) {
        startedHere = Date.now();
      }
    } finally {
      pendant.set({ captureBusy: false });
    }
  }

  async function marker() {
    if (await step('add_marker')) app.toast(t('markerAdded'));
  }

  function chooseSource(anchor) {
    const current = pendant.status()?.settings?.source ?? 'mic';
    openMenu(app, {
      anchor, label: t('source'),
      items: ['mic', 'omi'].map(id => ({ id, label: sourceWords(t, id), checked: id === current })),
      onSelect: id => { if (id !== current) app.call('settings.set', { values: { source: id } }).catch(() => {}); },
    });
  }

  function view() {
    const status = pendant.status();
    const state = status?.state ?? 'idle';
    const live = LIVE.has(state);
    return {
      language: pendant.language(), state, live, recording: state === 'recording',
      off: !status || pendant.stopped(), busy: !!pendant.local.captureBusy,
      source: live ? status.session?.source || status.settings?.source : status?.settings?.source ?? 'mic',
    };
  }

  function build(v) {
    const mark = h('button', {
      type: 'button', class: 'record-mark', 'aria-label': v.live ? t('finish') : t('record'), title: v.live ? t('finish') : t('record'),
      disabled: v.off || v.busy, dataset: { action: 'record', state: v.state, focus: 'record' }, on: { click: () => capture('record') },
    });
    mark.innerHTML = brandMark('record-mark-glyph');
    const label = v.live ? (v.recording ? t('recording') : t('paused')) : t('pressToRecord');
    const text = h('div', { class: 'record-text' },
      h('span', { class: 'record-state' }, label),
      v.live ? h('span', { class: 'record-timer', dataset: { recordTimer: '' } }, clock(elapsed(pendant.status(), startedHere))) : null,
      h('button', { type: 'button', class: 'record-source', 'aria-haspopup': 'menu', 'aria-label': `${t('source')}: ${sourceWords(t, v.source)}`,
        disabled: v.off || v.busy || v.live, dataset: { action: 'source', focus: 'source' }, on: { click: event => chooseSource(event.currentTarget) } },
      sourceWords(t, v.source)));
    const controls = v.live ? h('div', { class: 'record-actions' },
      h('button', { type: 'button', class: 'button', disabled: v.busy, dataset: { action: 'pause-resume', focus: 'pause-resume' }, on: { click: () => capture('pause-resume') } }, v.recording ? t('pause') : t('resume')),
      h('button', { type: 'button', class: 'button', disabled: v.busy, dataset: { action: 'marker', focus: 'marker' }, on: { click: marker } }, t('marker')),
      h('button', { type: 'button', class: 'button button-primary', disabled: v.busy, dataset: { action: 'finish', focus: 'finish' }, on: { click: () => capture('finish') } }, t('finish'))) : null;
    return [h('div', { class: 'record-row' }, mark, text), controls];
  }

  function tick() {
    const node = element.querySelector('[data-record-timer]');
    if (node) node.textContent = clock(elapsed(pendant.status(), startedHere));
  }

  function draw() {
    const v = view();
    redraw(JSON.stringify(v), () => build(v));
    if (v.recording && !ticking) ticking = setInterval(tick, 1000);
    if (!v.recording && ticking) { clearInterval(ticking); ticking = null; }
    if (v.live) tick();
  }

  const off = pendant.on(draw);
  draw();
  return { element, unmount() { off(); clearInterval(ticking); element.remove(); } };
}
