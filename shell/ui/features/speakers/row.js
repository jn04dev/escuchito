// The reader's row of speakers (UI-6) for one recording: a chip for each speaker merged into
// none (chip.js), or, when it has none, one plain line that says why. It reads the recording
// again after each edit made in it.
import { speakerChip } from './chip.js';
import { settleClips } from './clip.js';
import { firstControl, keepFocus, lost } from './focus.js';
import { svgIcon } from '../../ui/dom.js';
import { undoWords } from './words.js';
import { dropView, keepView, lastUndo, latestView, speakerEdit, undoLast, watchEdits } from './session.js';

// The one plain line of a recording with no speaker chips, from its speaker step's status
// (core speakers/store.py) and why it has no speakers (library/audio_view.py `speakers_reason`),
// or null when it has chips. `retry` is offered only where the core takes speakers.retry: a
// failed step outside Deleted whose audio was kept. A part whose audio could not be kept
// (`not_kept`) has no words here: the reader's own line says it, as the reader owns the
// recording's audio state (L09 deferred row 28).
export function plainState(view, t) {
  const status = view.speakers_status;
  const reason = view.speakers_reason;
  const expired = reason === 'expired' || (reason === 'no_audio' && view.audio?.state === 'expired');
  if (status === 'ready') return view.speakers?.length ? null : { words: t('noneFound') };
  if (status === 'failed') {
    return reason === 'not_kept' ? { words: '' } : { words: t('failed'), retry: !view.deleted };
  }
  if (status === 'pending' || status === 'running') return { words: t('pending') };
  if (status === 'none') return { words: t('tooShort') };
  if (reason === 'not_kept') return { words: '' };
  if (expired) return { words: t('expired') };
  if (reason === 'no_audio' || status === 'no_audio') return { words: t('noAudio') };
  return { words: t('notYet') };
}

// A reader may mount a recording's row again (on a library change, say), and the old row takes
// the focused control away with it: the keyboard's place is handed to the next row of that
// recording, which takes it on its first draw in the document.
const handoffs = new WeakMap();

export function mountSpeakerRow(host, app, recording) {
  const t = app.i18n.forModule('speakers');
  const { h } = app;
  const root = h('div', { class: 'speaker-row', dataset: { recordingId: recording.id } });
  let asked = 0;
  let gone = false;
  let editing = 0;   // edits in flight: each places the keyboard itself once it lands

  const row = {
    view: recording,
    // The name each unnamed voice "sounds like", by speaker id (speakers.suggestion; the core
    // offers none while the setting is off, SPK-9).
    offers: new Map(),
    naming: new Map(),
    redraw: () => draw(),
    focusChip(speakerId) {
      root.querySelector(`.speaker-chip[data-speaker-id="${speakerId}"] .speaker-name`)?.focus();
    },
    // One speaker edit: true when the core took it (a refusal shows as the shell's toast). An
    // edit can take away the control that made it (a merged chip, an answered offer): the
    // keyboard then lands on Undo rather than on the page.
    async edit(method, params) {
      editing += 1;
      let done;
      try {
        done = await speakerEdit(app, method, params);
        await refresh();
      } finally { editing -= 1; }
      if (lost(app.doc)) landing()?.focus();
      return done !== null;
    },
  };

  // Only the newest read of each is drawn: an older one landing late cannot undo a newer one.
  // The recording the reader gives is fresh, so a mount reads only its offers.
  let offersAsked = 0;
  async function readOffers() {
    const mine = ++offersAsked;
    let offered;
    try { offered = await app.rpc.call('speakers.suggestion', { session_id: row.view.id }); } catch { return false; }
    if (gone || mine !== offersAsked) return false;
    row.offers = new Map((offered?.suggestions ?? []).map(offer => [offer.speaker_id, offer]));
    return true;
  }
  async function readView() {
    const mine = ++asked;
    let next;
    try { next = await app.rpc.call('library.recording', { id: row.view.id }); } catch { return false; }
    if (gone || mine !== asked) return false;
    row.view = next;
    keepView(app, next);
    return true;
  }
  async function refresh({ view = true } = {}) {
    const read = await Promise.all([view ? readView() : false, readOffers()]);
    if (read.some(Boolean)) draw();
  }

  async function undo() {
    await undoLast(app, row.view.id);
    await refresh();
  }

  async function retry() {
    try { await app.call('speakers.retry', { session_id: row.view.id }); } catch { return; }
    await refresh();
  }

  // A redraw keeps the keyboard's place (focus.js). When its control is gone (an edit took
  // it, or Undo was pressed) it lands on Undo, else on the first speaker's name, else Retry;
  // while an edit is in flight, the edit places it (on its Undo) once it lands.
  const landing = () => (editing ? null : root.querySelector('.speaker-undo')
    ?? [...root.querySelectorAll('.speaker-name')].find(button => !button.disabled) ?? firstControl(root.querySelector('.speaker-state')));
  const draw = () => { keepFocus(app.doc, root, paint, landing); takeHandoff(); };
  function takeHandoff() {
    const handed = handoffs.get(app);
    if (handed?.id !== row.view.id || !app.doc.contains(root)) return;
    handoffs.delete(app);
    if (lost(app.doc)) ((handed.key && root.querySelector(`[data-focus-key="${handed.key}"]`)) || landing())?.focus();
  }

  function paint() {
    const view = row.view;
    const typing = [...row.naming.values()].find(field => field.element.contains(app.doc.activeElement));
    for (const id of row.naming.keys()) if (!view.speakers.some(s => s.id === id)) row.naming.delete(id);
    const parts = [];
    const plain = plainState(view, t);
    if (plain) {
      parts.push(h('p', { class: 'speaker-state' }, h('span', {}, plain.words),
        plain.retry ? [' ', h('button', { type: 'button', class: 'button', dataset: { focusKey: 'retry' }, on: { click: retry } }, t('retry'))] : null));
    } else {
      parts.push(h('ul', { class: 'speaker-chips', 'aria-label': t('speakers') }, view.speakers.map(s => speakerChip(app, row, s))));
    }
    const pending = lastUndo(app);
    if (pending?.session_id === view.id) {
      parts.push(h('button', { type: 'button', class: 'button speaker-undo', on: { click: undo } },
        svgIcon(app.doc, 'undo'), h('span', {}, undoWords(pending.kind, t))));
    }
    root.replaceChildren(...parts);
    typing?.focus();
    if (app.doc.contains(root)) settleClips(app);
  }

  keepView(app, recording);
  draw();
  host.replaceChildren(root);
  takeHandoff();
  refresh({ view: false });
  // The offers follow the setting: read them again when it changes.
  let suggesting = app.state.settings()?.suggest_names;
  const onState = () => {
    const now = app.state.settings()?.suggest_names;
    if (now !== suggesting) { suggesting = now; refresh({ view: false }); }
  };
  const stops = [watchEdits(app, () => draw()), app.on('library_changed', () => refresh()), app.i18n.onChange(() => draw()), app.state.on(onState)];
  return {
    unmount() {
      gone = true;
      for (const stop of stops) stop();
      if (latestView(app, row.view.id) === row.view) dropView(app, row.view.id);
      const had = app.doc.activeElement;
      if (had && had !== app.doc.body && root.contains(had)) handoffs.set(app, { id: row.view.id, key: had.dataset?.focusKey ?? null });
      root.remove();
      settleClips(app);
    },
  };
}
