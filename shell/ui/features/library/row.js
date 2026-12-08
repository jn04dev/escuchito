// One recording in a list (LIB-3, LIB-7): its clock, title and length, then what it is: its
// source, its speakers (names, else a count), and where its time came from. A pendant's time
// is said to be the pendant's clock, which can be wrong (lessons L16, L21); an import has no
// recorded time and shows only when it was imported; a live recording has no separate import.
// When the recording's own date is not the day it is listed under (01:30 belongs to the day
// before, LIB-5), its date is shown too.
//
// The core's queue (status `queue`: a part `captured`, `transcribing` or `failed`, with its
// session) shows on the recording's row; a failed part (W15) with the core's reason and a Retry
// that sends that part to library.retry_part. The work in progress (`renderWork`) draws the
// parts Recent gives it: those of recordings not listed yet (recent.js chooses which).
//
// `renderRow(item, view)`: `item` is one recording of library.days or library.search; `view`
// is `{ h, t, ctx, parts, retryPart(segmentId) }`, `parts` the queue by session
// (`partsBySession`).
import { durationText, shortDate, wall } from './format.js';

export function sourceText(source, t) {
  return { omi: t('sourcePendant'), omi_offline: t('sourcePendant'), offline: t('sourcePendant'), mic: t('sourceMic'), file: t('sourceFile'), ingest: t('sourceFile') }[source] ?? null;
}

export function speakersText({ count = 0, names = [] } = {}, t) {
  if (names.length) {
    const named = names.join(', ');
    return count > names.length ? t('speakersNamedMore', { names: named, more: count - names.length }) : named;
  }
  if (!count) return null;
  return count === 1 ? t('speakerOne') : t('speakerMany', { count });
}

// "11:05", or "Sat 21 Nov, 01:30" when the stamp's date is not the listed day.
function when(stamp, day, ctx) {
  const at = wall(stamp);
  if (!at) return '';
  return at.iso === day ? at.clock : ctx.t('dateAndClock', { date: shortDate(stamp, ctx), clock: at.clock });
}

function metaPieces(item, view) {
  const { h, t, ctx } = view;
  const piece = (text, extra = {}) => (text ? h('span', { ...extra, class: `meta${extra.class ? ` ${extra.class}` : ''}` }, text) : null);
  const recorded = wall(item.recorded_at);
  const pieces = [piece(sourceText(item.source, t)), piece(speakersText(item.speakers, t))];
  if (recorded && recorded.iso !== item.day) pieces.push(piece(shortDate(item.recorded_at, ctx)));
  if (item.recorded_time_source === 'mac' && recorded) pieces.push(piece(t('clockMac')));
  if (item.recorded_time_source === 'device' && recorded) pieces.push(piece(t('clockPendant'), { class: 'meta-pendant-clock', title: t('clockPendantHelp') }));
  if (item.imported_at) pieces.push(piece(t('importedAt', { when: when(item.imported_at, item.day, ctx) })));
  if (item.no_speech) pieces.push(piece(t('markNoSpeech'), { class: 'meta-mark' }));
  if (item.unreadable) pieces.push(piece(t('markUnreadable'), { class: 'meta-mark meta-unreadable', title: t('markUnreadableHelp') }));
  // Partial (a part failed or stopped early); a failed part still in the queue says more, below.
  const failedInQueue = (view.parts?.get(item.id) ?? []).some(part => part.status === 'failed');
  if ((item.partial || item.status === 'failed') && !failedInQueue) pieces.push(piece(t('markPartial'), { class: 'meta-mark meta-partial', title: t('markPartialHelp') }));
  return pieces;
}

const ACTIVE_PART = new Set(['recording', 'captured', 'transcribing']);

export function isRecordingInProgress(item, parts) {
  if (!item) return false;
  if (item.status === 'open' || item.status === 'ended') return true;
  return (parts?.get(item.id) ?? []).some(part => ACTIVE_PART.has(part.status));
}

// The queue's parts by session: `Map(session_id => [part, ...])`.
export function partsBySession(queue) {
  const out = new Map();
  for (const part of Array.isArray(queue) ? queue : []) {
    if (!out.has(part.session_id)) out.set(part.session_id, []);
    out.get(part.session_id).push(part);
  }
  return out;
}

function partState(part, t) {
  return { transcribing: t('partTranscribing'), captured: t('partWaiting'), failed: t('partFailed') }[part.status] ?? null;
}

function retryButton(part, { h, t, retryPart }) {
  return h('button', { type: 'button', class: 'button button-small', dataset: { action: 'retry-part', segment: part.id, focus: `retry:${part.id}` },
    on: { click: () => retryPart(part.id) } }, t('retry'));
}

// A listed recording's parts in the queue: a failed one with its reason and Retry, else what
// is being done.
function problems(item, view) {
  const { h, t } = view;
  return (view.parts?.get(item.id) ?? []).map(part => (part.status === 'failed'
    ? h('p', { class: 'recording-problem' }, h('span', { class: 'problem-text' }, t('partFailedBecause', { error: part.error || t('noReason') })), retryButton(part, view))
    : h('p', { class: 'recording-progress' }, partState(part, t) ?? '')));
}

// The work in progress: the parts it is given (recent.js chooses them), or null when there are
// none.
export function renderWork(parts, view) {
  const { h, t } = view;
  if (!parts.length) return null;
  const items = parts.map(part => h('li', { class: `work-item work-${part.status}` },
    [partState(part, t), sourceText(part.source, t), durationText(part.duration_s, t)].filter(Boolean).join(' · '),
    part.status === 'failed' ? [' ', h('span', { class: 'problem-text' }, part.error || ''), retryButton(part, view)] : null));
  return h('section', { class: 'work', 'aria-live': 'polite' }, h('h3', { class: 'work-title' }, t('workTitle')), h('ul', { class: 'work-items' }, items));
}

// `extra`: what follows the row inside it (a search's passages).
// A row is its checkbox (UI-9: `view.selected(id)`, `view.select(id, on, event)`) and a button
// that opens the recording (`view.open(id)`); what is wrong with a part, and a search's
// passages, follow it.
export function renderRow(item, view, extra = null) {
  const { h, t } = view;
  const title = item.title ?? t('untitled');
  const box = h('input', { type: 'checkbox', class: 'recording-select', dataset: { action: 'select', focus: `select:${item.id}` }, 'aria-label': t('selectRecording', { title }),
    on: { click: event => view.select?.(item.id, box.checked, event) } });
  box.checked = !!view.selected?.(item.id);
  const row = h('li', { class: `recording${box.checked ? ' is-selected' : ''}`, dataset: { id: item.id } },
    box,
    h('button', { type: 'button', class: 'recording-open', dataset: { action: 'open', focus: `open:${item.id}` }, on: { click: () => view.open?.(item.id) } },
      h('span', { class: 'recording-main' },
        h('span', { class: 'recording-time' }, item.clock ?? ''),
        h('span', { class: 'recording-title' }, title),
        h('span', { class: 'recording-duration' }, durationText(item.duration_s, t))),
      h('span', { class: 'recording-meta' }, metaPieces(item, view))),
    problems(item, view),
    extra);
  if (view.onContextMenu) {
    row.addEventListener('contextmenu', event => {
      const sel = row.ownerDocument?.defaultView?.getSelection?.();
      if (sel && !sel.isCollapsed && sel.anchorNode && row.contains(sel.anchorNode)) return;
      event.preventDefault();
      event.stopPropagation();
      view.onContextMenu(item, event, row);
    });
  }
  return row;
}
