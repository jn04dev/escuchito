// One day as a block (UI-2), for Recent, the search results and Deleted: a sticky header with
// the date badge, the day's heading and totals, and the strip from Morning's start to the next
// Morning's start with the four parts tinted and filled where recordings fall; then the
// recordings under Morning, Afternoon, Evening and Night, an empty part not shown.
//
// `renderDay(day, view)`: `day` is `{ day, totals, parts }` as library.days gives it (a search
// day is reshaped to it by the caller, with its own `totalsText`); `view` is
// `{ h, t, ctx, dayParts, row(item) }`, where `row` draws one recording.
import { dayBadge, dayHeading, durationText } from './format.js';

export const PARTS = Object.freeze(['morning', 'afternoon', 'evening', 'night']);
export const DEFAULT_DAY_PARTS = Object.freeze(['04:00', '12:00', '17:00', '22:00']);
const DAY = 1440;
const minutes = clock => Number(String(clock).slice(0, 2)) * 60 + Number(String(clock).slice(3, 5));
const percent = value => `${Number(value.toFixed(3))}%`;

// The strip: a 24-hour bar from Morning's start, each part a tinted band, each recording a mark
// from its clock for its length. Decorative: the list under it says the same in words.
function renderStrip(day, { h, dayParts }) {
  const starts = (dayParts?.length === 4 ? dayParts : DEFAULT_DAY_PARTS).map(minutes);
  const fromMorning = at => (((at - starts[0]) % DAY) + DAY) % DAY;
  const placed = (element, left, width) => { Object.assign(element.style, { left: percent(left), width: percent(width) }); return element; };
  const bands = PARTS.map((part, at) => {
    const left = fromMorning(starts[at]);
    const right = at === 3 ? DAY : fromMorning(starts[at + 1]);
    return placed(h('span', { class: `strip-part strip-${part}`, dataset: { part } }), (left / DAY) * 100, ((right - left) / DAY) * 100);
  });
  const marks = PARTS.flatMap(part => day.parts[part] ?? []).map(item => {
    const left = (fromMorning(minutes(item.clock)) / DAY) * 100;
    const width = Math.min(100 - left, Math.max(0.35, (Number(item.duration_s) / 86400) * 100));
    return placed(h('span', { class: 'strip-mark', dataset: { id: item.id } }), left, width);
  });
  return h('div', { class: 'day-strip', 'aria-hidden': 'true' }, bands, marks);
}

export function partName(part, t) {
  return { morning: t('partMorning'), afternoon: t('partAfternoon'), evening: t('partEvening'), night: t('partNight') }[part];
}

export function recordingsText(count, t) {
  return count === 1 ? t('recordingOne') : t('recordingMany', { count });
}

export function renderDay(day, { h, t, ctx, row, dayParts }) {
  const badge = dayBadge(day.day, ctx);
  const headingId = `day-${day.day}`;
  const header = h('header', { class: 'day-header' },
    h('div', { class: 'day-badge', 'aria-hidden': 'true' },
      h('span', { class: 'day-badge-weekday' }, badge.weekday), h('span', { class: 'day-badge-number' }, badge.day)),
    h('div', { class: 'day-title' },
      h('h3', { class: 'day-heading', id: headingId }, dayHeading(day.day, ctx)),
      h('p', { class: 'day-totals' }, day.totalsText ?? t('dayTotals', { recordings: recordingsText(day.totals.recordings, t), duration: durationText(day.totals.duration_s, t) }))),
    renderStrip(day, { h, dayParts }));
  const parts = PARTS.filter(part => day.parts[part]?.length).map(part => h('div', { class: 'day-part', dataset: { part } },
    h('h4', { class: 'day-part-name' }, partName(part, t)),
    h('ul', { class: 'recordings' }, day.parts[part].map(item => row(item)))));
  return h('section', { class: 'day', dataset: { day: day.day }, 'aria-labelledby': headingId }, header, parts);
}
