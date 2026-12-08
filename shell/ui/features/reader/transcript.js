// The transcript's turns and notices, drawn into the reader (UI-6, UI-7, LIB-4).
//
// `renderTranscript(host, blocks, { h, t, label, onRetry, onPlayFrom })` draws each turn as
// its speaker (a name or a number, `label`), its time on the session clock and its text, one
// element per piece (`data-line` is the piece's line, `data-start` and `data-end` its times);
// each notice (a non-speech row, notices.js) as a line marked `data-row="<type>"`, a marker
// inside the turn it falls in. A turn with no speaker (a recording with none: each line is a
// turn) is `turn-plain`, its time beside its words. A turn takes focus (Up and Down). With
// `onPlayFrom` (the recording has a player) a turn's time is a button that plays from it. Each
// turn has a copy action (`onCopyTurn(turn)`) and an empty `[data-turn-actions]` element for the
// speakers feature's actions on that turn (`onTurn(element, turn)`, after drawing). A failed
// part's notice has Retry, which calls `onRetry(row, button)`. The text is plain text nodes,
// selectable everywhere.
import { clock } from './dates.js';
import { noticeOf } from './notices.js';
import { svgIcon } from '../../ui/dom.js';

function notice(row, { h, t, onRetry }) {
  const { label, detail } = noticeOf(row, t);
  const retry = row.type === 'failed' && onRetry
    ? h('button', { type: 'button', class: 'button notice-action' }, t('retry'))
    : null;
  retry?.addEventListener('click', () => onRetry(row, retry));
  return h('p', { class: `notice notice-${row.type}`, dataset: { row: row.type } },
    detail || retry ? [h('span', { class: 'notice-label' }, label), detail ? h('span', { class: 'notice-detail' }, detail) : null, retry] : label);
}

function turn(block, options) {
  const { h, label } = options;
  const body = [];
  let words = [];
  const flush = () => { if (words.length) body.push(h('p', { class: 'turn-text' }, words)); words = []; };
  for (const item of block.items) {
    if (item.kind === 'notice') { flush(); body.push(notice(item.row, options)); continue; }
    if (words.length) words.push(' ');
    words.push(h('span', { class: 'piece', dataset: { line: item.line, start: item.start_s, end: item.end_s } }, item.text));
  }
  flush();
  const { t, onPlayFrom, onCopyTurn, doc } = options;
  const time = onPlayFrom
    ? h('button', { type: 'button', class: 'turn-time', 'aria-label': t('playFrom', { time: clock(block.start_s) }) }, clock(block.start_s))
    : h('span', { class: 'turn-time' }, clock(block.start_s));
  if (onPlayFrom) time.addEventListener('click', () => onPlayFrom(block.start_s));
  const copy = h('button', { type: 'button', class: 'icon-button turn-copy', 'aria-label': t('copyTurn'), title: t('copyTurn') }, svgIcon(doc, 'copy'));
  copy.addEventListener('click', () => onCopyTurn(block));
  const actions = h('span', { class: 'turn-actions', dataset: { turnActions: '' } });
  const element = h('div', { class: block.speaker ? 'turn' : 'turn turn-plain', tabindex: '-1', dataset: { start: block.start_s } },
    h('div', { class: 'turn-head' },
      block.speaker ? h('span', { class: 'turn-speaker' }, label(block.speaker)) : null,
      time, actions, copy),
    body);
  options.turns.push([actions, block]);
  return element;
}

export function renderTranscript(host, blocks, options) {
  const drawing = { ...options, turns: [] };
  host.replaceChildren(...blocks.map(block => (block.kind === 'turn' ? turn(block, drawing) : notice(block.row, drawing))));
  for (const [element, block] of drawing.turns) options.onTurn?.(element, block);
}
