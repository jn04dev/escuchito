// The reader (L18): one recording as turns with times, the player, copy, the summary and its
// states, rename and retry (UI-6 to UI-8). It slides over the right 62% of the main area
// (UI-1). The names and arguments below are L16's contract (plan 6.3):
//
//   mountReader(host, app)              the shell mounts it once into the reader layer; it
//                                       follows the route #/rec/<id>/<line> (app.router)
//   openRecording(app, id, { line })    any feature opens a recording, at a line, through
//                                       the route; `line` is a line's name "<segment_id>:
//                                       <start_s>" or a line itself ({ segment_id, start_s },
//                                       a search passage's `line`)
//   currentRecording()                  the id open now, or null (the export sheet reads it)
//
// THE SPEAKERS' SEAM (L19 fills features/speakers/). The reader mounts
// `speakers.mountSpeakerRow(host, app, recording)` into its speaker row (between the summary
// and the transcript) when a recording opens, and `speakers.mountTurnActions(host, app,
// recording, turn)` into each turn's `[data-turn-actions]` element (in the turn's head, beside
// its time) after each drawing; `turn` is `{ speaker, start_s, end_s, items }`, with the
// line's `segment_id` when the turn is one line (turns.js), and a turn's actions are let go
// before the next drawing. The row is mounted once per recording opened and unmounted when
// that recording closes (the reader closes, or opens another); when the open recording changes
// in the library (`library_changed`) the reader asks for it again and, if it differs, draws it
// again and calls the row's `update(recording)` if it has one; if the core now refuses it (gone
// to the Trash), the reader shows the missing state, as on opening (a stopped core keeps the
// view: the shell's banner says so). (L19 reads its row's recording again on library_changed
// itself.)
//
// Opened at a line, the reader marks that line, scrolls to it and puts the player there
// (UI-5). Kept audio plays through the asset protocol (AUD-4) from the list `library.audio`
// gives (timeline.js); clicking a line plays from it, and the line being spoken is marked and
// kept in view until the user scrolls away (UI-6). Keys (UI-15): Space plays and pauses, Up
// and Down move through the turns, Enter plays from the focused turn, Esc closes.
//
// `mountReader` takes a third argument only in tests: `{ window, makeAudio }` in place of
// the browser's window and audio elements.
import { blocksOf, copyText, lineKey, turnText, unlabelledParts } from './turns.js';
import { datedLines } from './dates.js';
import { renderTranscript } from './transcript.js';
import { renderSummary } from './summary.js';
import { stateLines } from './states.js';
import { createPlayback } from './playback.js';
import { cleanText, writeClipboard } from './copy.js';
import { svgIcon } from '../../ui/dom.js';
import { openRenameSheet } from './rename.js';
import * as speakersFeature from '../speakers/speakers.js';
import { openExportSheet } from '../export/export.js';
import { refreshLibrary } from '../library/library.js';

let openId = null;
let summaryOpen = true;   // the summary section's state, kept while the app runs
const CONTROL = 'button, input, select, textarea, a[href], summary, [role="button"]';
const UNDO_MS = 10_000;
const ACTIVE_PART = new Set(['recording', 'captured', 'transcribing']);

export function openRecording(app, id, { line = null } = {}) {
  const name = line == null ? null : typeof line === 'string' ? line : lineKey(line);
  app.router.navigate({ name: 'reader', id, line: name });
}

export function currentRecording() { return openId; }

export function mountReader(host, app, options = {}) {
  const t = app.i18n.forModule('reader');
  const { h, icon, doc } = app;
  const env = options.window ?? doc.defaultView ?? globalThis;
  const makeAudio = options.makeAudio ?? (() => doc.createElement('audio'));
  const speakers = options.speakers ?? speakersFeature;
  const exportSheet = options.exportSheet ?? openExportSheet;
  let back = app.router.current().name === 'reader' ? { name: 'home' } : app.router.current();
  let shown = null;   // { id, recording, line }
  let asked = 0;
  let row = null;           // the speakers feature's row, while `rowOpen`
  let rowOpen = false;
  let turnRegions = [];     // its actions on each turn
  let refreshing = 0;
  let busyReview = false;

  const title = h('h2', { class: 'reader-title', id: 'reader-title' });
  const rename = h('button', { type: 'button', class: 'icon-button reader-rename', on: { click: () => shown && openRenameSheet(app, t, shown.recording) } }, svgIcon(doc, 'rename'));
  const deleteBtn = h('button', { type: 'button', class: 'icon-button reader-delete', dataset: { action: 'delete' }, on: { click: () => deleteCurrent() } }, svgIcon(doc, 'trash'));
  const restoreBtn = h('button', { type: 'button', class: 'icon-button reader-restore', dataset: { action: 'restore' }, hidden: true, on: { click: () => restoreCurrent() } }, svgIcon(doc, 'restore'));
  const close = h('button', { type: 'button', class: 'icon-button reader-close', on: { click: () => app.router.navigate(back) } }, icon('close'));
  const dates = h('div', { class: 'reader-dates' });
  const copyAll = h('button', { type: 'button', class: 'button reader-copy' }, svgIcon(doc, 'copy'), h('span', { class: 'button-label' }));
  const exportOne = h('button', { type: 'button', class: 'button reader-export', on: { click: () => shown && exportSheet(app, [shown.id]) } },
    svgIcon(doc, 'export'), h('span', { class: 'button-label' }));
  const actions = h('div', { class: 'reader-actions' }, copyAll, exportOne);
  const playerHost = h('div', { class: 'reader-player' });
  const states = h('div', { class: 'reader-states' });
  const summary = h('section', { class: 'reader-summary', hidden: true });
  const speakerHost = h('div', { class: 'reader-speakers' });
  const transcript = h('div', { class: 'reader-transcript' });
  const body = h('div', { class: 'reader-body' }, states, summary, speakerHost, transcript);
  const article = h('article', { class: 'reader', 'aria-labelledby': 'reader-title' },
    h('header', { class: 'reader-head' }, h('div', { class: 'reader-bar' }, title, rename, deleteBtn, restoreBtn, close), dates, actions, playerHost),
    body);
  const playback = createPlayback({ app, env, doc, h, t, makeAudio, host: playerHost, transcript, body });

  function label(speaker) {
    if (speaker.id === null) return t('unknownSpeaker');
    return speaker.name || t('speaker', { label: speaker.label });
  }

  function isInProgress(recording) {
    if (!recording) return false;
    if (recording.status === 'open' || recording.status === 'ended') return true;
    const queue = app.state.status()?.queue;
    return Array.isArray(queue) && queue.some(part => part.session_id === recording.id && ACTIVE_PART.has(part.status));
  }

  function updateHeaderReviewButtons() {
    if (!shown) return;
    const { recording } = shown;
    const isDeleted = !!recording.deleted;
    const active = isInProgress(recording);
    rename.hidden = isDeleted;
    deleteBtn.hidden = isDeleted;
    restoreBtn.hidden = !isDeleted;
    deleteBtn.disabled = busyReview || active;
    restoreBtn.disabled = busyReview;
    const deleteLabel = active ? t('deleteInProgress') : t('delete');
    for (const [button, words] of [[close, t('close')], [rename, t('rename')], [deleteBtn, deleteLabel], [restoreBtn, t('restore')]]) {
      button.setAttribute('aria-label', words);
      button.setAttribute('title', words);
    }
  }

  // The core would not open it (none, or in the Trash): say so, with nothing else to act on.
  function showMissing() {
    playback.drop();
    closeRow();
    dropTurnActions();
    shown = null;
    openId = null;
    title.textContent = '';
    actions.hidden = true;
    rename.hidden = true;
    deleteBtn.hidden = true;
    restoreBtn.hidden = true;
    for (const part of [dates, summary, transcript]) part.replaceChildren();
    summary.hidden = true;
    states.replaceChildren(h('p', { class: 'reader-state', dataset: { state: 'missing' } }, t('stateMissing')));
  }

  function draw({ scroll = false } = {}) {
    const { recording } = shown;
    actions.hidden = false;
    title.textContent = recording.title ?? t('untitled');
    updateHeaderReviewButtons();
    dates.replaceChildren(...datedLines(recording, t).map(line => h('p', { class: 'reader-date' }, line)));
    copyAll.querySelector('.button-label').textContent = t('copyTranscript');
    exportOne.querySelector('.button-label').textContent = t('export');
    states.replaceChildren(...stateLines(recording, t).map(({ state, text }) => h('p', { class: 'reader-state', dataset: { state } }, text)));
    drawSummary();
    shown.blocks = blocksOf(recording.rows, { unlabelled: unlabelledParts(recording) });
    copyAll.disabled = !shown.blocks.some(block => block.kind === 'turn');
    drawRow();
    dropTurnActions();
    transcript.toggleAttribute('data-playable', !!recording.audio?.player);
    renderTranscript(transcript, shown.blocks, {
      h, t, doc, label, onRetry: retryPart, onPlayFrom: recording.audio?.player ? playback.playFrom : null, onCopyTurn: turn => copy(turnText(turn), t('copied')),
      onTurn: (element, turn) => turnRegions.push(speakers.mountTurnActions(element, app, recording, turn)),
    });
    playback.drawn({ line: shown.line, scroll });
  }

  // -- the speakers' seam (see the header) --------------------------------------------------

  function drawRow() {
    const { recording } = shown;
    if (rowOpen) { row?.update?.(recording); return; }
    rowOpen = true;
    row = speakers.mountSpeakerRow(speakerHost, app, recording) ?? null;
  }
  function closeRow() {
    if (rowOpen) row?.unmount?.();
    row = null;
    rowOpen = false;
    speakerHost.replaceChildren();
  }
  function dropTurnActions() {
    for (const region of turnRegions.splice(0)) region?.unmount?.();
  }

  // The open recording changed in the library: draw it again if the core says something new,
  // where the reader was; a new list of kept files makes a new player, where the old one was
  // (its position, speed and play or pause). One the core no longer opens shows the missing
  // state.
  async function refresh() {
    if (!shown) return;
    const { id } = shown;
    const ask = ++refreshing;
    let recording;
    try {
      recording = await app.rpc.call('library.recording', { id });
    } catch (error) {
      if (ask === refreshing && shown?.id === id && !error?.stopped) showMissing();
      return;
    }
    if (ask !== refreshing || shown?.id !== id || JSON.stringify(recording) === JSON.stringify(shown.recording)) return;
    const kept = JSON.stringify(shown.recording.audio);
    shown.recording = recording;
    const top = body.scrollTop;
    draw();
    body.scrollTop = top;
    if (JSON.stringify(recording.audio) !== kept) {
      const resume = playback.where();
      playback.drop();
      playback.open(recording, shown.line, { resume });
    }
  }

  function drawSummary() {
    renderSummary(summary, shown.recording.summary, { h, t, open: summaryOpen, onToggle: open => { summaryOpen = open; }, onRetry: retrySummary });
  }

  // -- actions ------------------------------------------------------------------------------

  // UI-7: Copy transcript (every turn under its speaker's name, speech only, as the reading
  // copy's body), a turn's copy action, and a hand selection, which copies clean text.
  async function copy(text, done) {
    if (await writeClipboard(env, doc, text)) app.toast(done);
    else app.toast(t('copyFailed'), { kind: 'error' });
  }
  copyAll.addEventListener('click', () => { if (shown) copy(copyText(shown.blocks, { label }), t('transcriptCopied')); });
  article.addEventListener('copy', event => {
    const selection = env.getSelection?.();
    if (!selection || selection.isCollapsed || !selection.rangeCount || !event.clipboardData) return;
    const text = cleanText(selection.getRangeAt(0).cloneContents());
    if (!text) return;
    event.clipboardData.setData('text/plain', text);
    event.preventDefault();
  });

  async function deleteCurrent() {
    if (!shown || busyReview || isInProgress(shown.recording)) return;
    const { id } = shown;
    busyReview = true;
    updateHeaderReviewButtons();
    try {
      await app.call('transcripts.review', { id, action: 'delete' });
    } catch {
      busyReview = false;
      updateHeaderReviewButtons();
      return;
    }
    busyReview = false;
    if (shown?.id === id) {
      playback.drop();
      app.router.navigate(back);
    }
    refreshLibrary(app);
    const toast = app.toast(t('movedToDeleted'), { timeout: UNDO_MS });
    const undo = h('button', {
      type: 'button',
      class: 'button button-small toast-undo',
      dataset: { action: 'undo' },
      on: {
        click: async () => {
          toast.dismiss();
          try {
            await app.call('transcripts.review', { id, action: 'restore' });
            refreshLibrary(app);
            app.toast(t('restored'));
          } catch {
            // refused: the shell shows the core's reason
          }
        },
      },
    }, t('undo'));
    toast.element.insertBefore(undo, toast.element.querySelector('.toast-dismiss'));
  }

  async function restoreCurrent() {
    if (!shown || busyReview) return;
    const { id } = shown;
    busyReview = true;
    updateHeaderReviewButtons();
    try {
      await app.call('transcripts.review', { id, action: 'restore' });
    } catch {
      busyReview = false;
      updateHeaderReviewButtons();
      return;
    }
    busyReview = false;
    refreshLibrary(app);
    app.toast(t('restored'));
    if (shown?.id === id) refresh();
  }

  // SUM-5: a retry action for a filtered, incomplete or refused summary (and an unavailable
  // or failed one). The core puts it back to `pending`, which the summary loop takes next.
  async function retrySummary(button) {
    const { id } = shown;
    button.disabled = true;
    try {
      const reply = await app.call('library.retry_summary', { id });
      if (shown?.id !== id) return;
      shown.recording = { ...shown.recording, summary: { ...shown.recording.summary, status: reply.analysis_status, error: '' } };
      drawSummary();
    } catch {
      button.disabled = false;
    }
  }

  // UI-12, W15: a failed part is tried again through library.retry_part. The core answers at
  // once and queues the part; a retried part of a published recording arrives as a recording
  // of its own, as in 0.2.10. A refusal shows as the shell's error toast (W33).
  async function retryPart(row, button) {
    button.disabled = true;
    try {
      await app.call('library.retry_part', { segment_id: row.segment_id });
      app.toast(t('retryingPart'));
    } catch {
      button.disabled = false;
    }
  }

  // -- the keys (UI-15) ---------------------------------------------------------------------

  function moveTurn(step, target) {
    const turns = [...transcript.querySelectorAll('.turn')];
    const at = turns.indexOf(target?.closest?.('.turn'));
    const next = at < 0 ? turns[step > 0 ? 0 : turns.length - 1] : turns[at + step];
    if (!next) return;
    next.focus();
    next.scrollIntoView?.({ block: 'nearest' });
  }

  function onKey(key, event) {
    const target = event.target;
    const control = target?.closest?.(CONTROL);
    switch (key) {
      case 'escape': app.router.navigate(back); return true;
      case 'space': return !control && playback.toggle();
      case 'up': case 'down': if (target?.closest?.('input, select, textarea')) return false; moveTurn(key === 'down' ? 1 : -1, target); return true;
      case 'enter': {
        const turn = target?.closest?.('.turn');
        if (!turn || control || !playback.has()) return false;
        playback.playFrom(Number(turn.querySelector('.piece')?.dataset.start ?? turn.dataset.start));
        return true;
      }
      default: return false;
    }
  }

  // -- the route ----------------------------------------------------------------------------

  async function load(id, line) {
    const ask = ++asked;
    let recording;
    try {
      // No refusal toast: the reader says it could not open it (a stopped core is the shell's
      // banner, through its core-error push).
      recording = await app.rpc.call('library.recording', { id });
    } catch (error) {
      if (ask === asked && !error?.stopped) showMissing();
      return;
    }
    if (ask !== asked || app.router.current().name !== 'reader' || app.router.current().id !== id) return;
    playback.drop();
    closeRow();
    shown = { id, recording, line };
    openId = id;
    draw({ scroll: true });
    playback.open(recording, line);
  }

  function follow(route) {
    if (route.name !== 'reader') {
      back = route;
      playback.drop();
      closeRow();
      dropTurnActions();
      shown = null;
      openId = null;
      asked += 1;
      return;
    }
    if (shown?.id !== route.id) { load(route.id, route.line); return; }
    shown.line = route.line;
    playback.goTo(route.line);
  }

  host.replaceChildren(article);
  const stopKeys = app.keys.register('reader', host, onKey);
  const stopRoute = app.router.on(follow);
  const stopLanguage = app.i18n.onChange(() => { if (shown) draw(); });
  const stopChanges = app.on('library_changed', refresh);
  const stopState = app.state.on(() => { if (shown) updateHeaderReviewButtons(); });
  follow(app.router.current());
  return {
    unmount() {
      stopKeys();
      stopRoute();
      stopLanguage();
      stopChanges();
      stopState();
      playback.drop();
      closeRow();
      dropTurnActions();
      openId = null;
      host.replaceChildren();
    },
  };
}
