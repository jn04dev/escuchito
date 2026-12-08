// The search's results in the main column (UI-2, UI-4, UI-5, LIB-2): the chips of what the
// core understood, each removable; the totals; then the passages grouped by day (each its own
// day block, day.js), then recording (its row, row.js), then passage. A date alone lists its
// recordings as the library does, with no passages.
//
// A chip is removed by cutting its span out of the text, as the core says (`understood`
// parts: `start` and `end` count characters, code points in the core's Python), so the text is
// cut by code point, never by UTF-16 unit (deferred ui-foundation row 58).
//
// A passage is a link to its recording at its line: `#/rec/<id>/<segment_id>:<start_s>`, the
// line's form the router names (core/router.js), opened through reader.openRecording; the
// reader marks the line (UI-5). Its line shows its time in the recording and who holds most of
// it; the words searched are marked in it, accents and case ignored, each a prefix of a word,
// as the core's index finds them.
import { formatRoute } from '../../core/router.js';
import { chipText, offsetText } from './format.js';
import { PARTS, recordingsText, renderDay } from './day.js';
import { renderRow } from './row.js';

const fold = text => String(text).normalize('NFD').replace(/\p{M}/gu, '').toLocaleLowerCase();
const WORD = /[\p{L}\p{N}]+/gu;

export function cutPart(text, part) {
  const chars = Array.from(String(text));
  chars.splice(part.start, part.end - part.start);
  return chars.join('').replace(/\s+/g, ' ').trim();
}

function passagesText(count, t) {
  return count === 1 ? t('passageOne') : t('passageMany', { count });
}

// `text` with every word that starts with a searched word marked.
function marked(text, words, h) {
  const wanted = words.flatMap(words => fold(words).match(WORD) ?? []);
  if (!wanted.length) return [text];
  const out = [];
  let at = 0;
  for (const match of String(text).matchAll(WORD)) {
    if (!wanted.some(word => fold(match[0]).startsWith(word))) continue;
    out.push(text.slice(at, match.index), h('mark', {}, match[0]));
    at = match.index + match[0].length;
  }
  out.push(text.slice(at));
  return out.filter(piece => piece !== '');
}

function speakerName(speaker, t) {
  if (!speaker) return null;
  return speaker.name || (speaker.label != null ? t('speakerNumber', { number: speaker.label }) : null);
}

function renderPassage(item, { before, line, after }, view) {
  const { h, t, words } = view;
  const at = `${line.segment_id}:${line.start_s}`;
  const who = speakerName(line.speaker, t);
  return h('li', { class: 'passage-item' }, h('a', {
    class: 'passage', href: formatRoute({ name: 'reader', id: item.id, line: at }), dataset: { line: at, focus: `passage:${at}` },
    on: { click: event => { event.preventDefault(); view.open(item.id, at); } },
  },
  before ? h('span', { class: 'passage-context' }, before.text) : null,
  h('span', { class: 'passage-line' },
    h('span', { class: 'passage-time' }, offsetText(line.start_s)),
    who ? h('span', { class: 'passage-speaker' }, who) : null,
    h('span', { class: 'passage-text' }, marked(line.text, words, h))),
  after ? h('span', { class: 'passage-context' }, after.text) : null));
}

function renderChips(answer, view) {
  const { h, t, ctx, icon } = view;
  return h('div', { class: 'search-chips', role: 'list', 'aria-label': t('understood') }, answer.understood.map((part, at) => {
    const text = chipText(part, ctx);
    return h('span', { class: 'search-chip', role: 'listitem', dataset: { kind: part.kind } },
      h('span', { class: 'chip-text' }, text),
      h('button', { type: 'button', class: 'chip-remove', dataset: { focus: `chip:${at}` }, 'aria-label': t('removeChip', { chip: text }), title: t('removeChip', { chip: text }),
        on: { click: () => view.removeChip(part) } }, icon('close')));
  }));
}

// A search day in the shape of a library day: its recordings under their parts.
function asDay(day, withPassages, t) {
  const parts = Object.fromEntries(PARTS.map(part => [part, day.recordings.filter(r => r.part === part)]));
  const totals = { recordings: day.recordings.length, duration_s: day.recordings.reduce((sum, r) => sum + Number(r.duration_s || 0), 0) };
  return { day: day.day, parts, totals, totalsText: withPassages ? passagesText(day.count, t) : null };
}

export function renderResults(search, view) {
  const { h, t } = view;
  const { answer } = search;
  if (!answer) return h('div', { class: 'results', 'aria-busy': 'true' });
  const withPassages = !!(answer.words?.length || answer.person);
  const { passages = 0, recordings = 0 } = answer.total ?? {};
  const total = !(withPassages ? passages : recordings) ? t('nothingFound')
    : withPassages ? t('hitsIn', { passages: passagesText(passages, t), recordings: recordingsText(recordings, t) }) : recordingsText(recordings, t);
  const rowView = { ...view, words: answer.words ?? [] };
  const row = item => renderRow(item, rowView, item.passages?.length ? h('ol', { class: 'passages' }, item.passages.map(p => renderPassage(item, p, rowView))) : null);
  const more = answer.next_offset != null ? h('button', { type: 'button', class: 'button more', dataset: { action: 'more-results', focus: 'more-results' }, disabled: search.loadingMore,
    on: { click: () => view.more() } }, t('moreResults')) : null;
  return h('div', { class: 'results' },
    h('header', { class: 'results-header' }, renderChips(answer, view), h('p', { class: 'results-total', role: 'status' }, total)),
    answer.days.map(day => renderDay(asDay(day, withPassages, t), { ...view, row })),
    more);
}
