// The month calendar in the sidebar (UI-3): a week starts on Monday; each day is shaded by how
// much was recorded on it (library.calendar's totals, on the logical day, LIB-5), today is
// marked, and the days that hold the search's hits are ringed (library.search `hit_days`). A
// click on a day puts that date into the search bar (model.putDate), so a day is found the
// one way anything is found. The previous and next buttons move a month.
import { libraryModel } from './model.js';
import { durationText, monthHeading, rangeText } from './format.js';
import { recordingsText } from './day.js';
import { svgIcon } from '../../ui/dom.js';
import { keepFocus } from './list-keys.js';

// How much was recorded, as a shade from 0 (nothing) to 4: under 15 minutes, under an hour,
// under three hours, three hours and more.
const LEVELS = [15 * 60, 60 * 60, 3 * 60 * 60];
export const level = seconds => (seconds > 0 ? 1 + LEVELS.filter(limit => seconds >= limit).length : 0);

const iso = (year, month, day) => `${year}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
function shiftMonth(month, by) {
  const [year, number] = month.split('-').map(Number);
  const at = new Date(Date.UTC(year, number - 1 + by, 1));
  return `${at.getUTCFullYear()}-${String(at.getUTCMonth() + 1).padStart(2, '0')}`;
}
// The short weekday names from Monday, in the app's language (5 January 2026 is a Monday).
function weekdays(locale) {
  const format = new Intl.DateTimeFormat(locale, { weekday: 'short', timeZone: 'UTC' });
  return Array.from({ length: 7 }, (_, at) => format.format(new Date(Date.UTC(2026, 0, 5 + at, 12))).replace(/\.$/, ''));
}

export function mountCalendar(host, app) {
  const { h } = app;
  const t = app.i18n.forModule('library');
  const model = libraryModel(app);
  const heading = h('h2', { class: 'calendar-month', 'aria-live': 'polite' });
  const previous = h('button', { type: 'button', class: 'icon-button', dataset: { action: 'previous-month' }, on: { click: () => move(-1) } }, svgIcon(app.doc, 'previous'));
  const next = h('button', { type: 'button', class: 'icon-button', dataset: { action: 'next-month' }, on: { click: () => move(1) } }, svgIcon(app.doc, 'next'));
  const names = h('div', { class: 'calendar-weekdays', 'aria-hidden': 'true' });
  const grid = h('div', { class: 'calendar-grid' });
  const root = h('section', { class: 'calendar' }, h('header', { class: 'calendar-header' }, previous, heading, next), names, grid);
  host.replaceChildren(root);

  function move(by) {
    const shown = model.calendar.month;
    if (shown) model.showMonth(shiftMonth(shown, by));
  }

  const render = () => keepFocus(grid, app.doc, draw);
  function draw() {
    for (const [button, key] of [[previous, t('previousMonth')], [next, t('nextMonth')]]) { button.setAttribute('aria-label', key); button.setAttribute('title', key); }
    root.setAttribute('aria-label', t('calendar'));
    const { answer, month } = model.calendar;
    if (!answer || !month) { heading.textContent = ''; grid.replaceChildren(); return; }
    const ctx = { t, locale: app.i18n.locale(), today: answer.today };
    heading.textContent = monthHeading(month, ctx);
    names.replaceChildren(...weekdays(ctx.locale).map(name => h('span', { class: 'calendar-weekday' }, name)));
    const totals = new Map(answer.days.map(day => [day.day, day]));
    const hits = new Set(model.query.trim() && model.search.text === model.query ? model.search.answer?.hit_days ?? [] : []);
    const [year, number] = month.split('-').map(Number);
    const first = new Date(Date.UTC(year, number - 1, 1)).getUTCDay();
    const length = new Date(Date.UTC(year, number, 0)).getUTCDate();
    const blanks = Array.from({ length: (first + 6) % 7 }, () => h('span', { class: 'calendar-blank', 'aria-hidden': 'true' }));
    const days = Array.from({ length }, (_, at) => {
      const day = iso(year, number, at + 1);
      const total = totals.get(day);
      const date = rangeText(day, day, ctx);
      const label = total ? t('calendarDay', { date, recordings: recordingsText(total.recordings, t), duration: durationText(total.duration_s, t) }) : t('calendarDayEmpty', { date });
      const future = Boolean(answer.today && day > answer.today && !total);
      return h('button', {
        type: 'button', class: 'calendar-day', 'aria-label': label, title: label, 'data-focus': `day:${day}`,
        'aria-current': day === answer.today ? 'date' : null,
        disabled: !!future,
        dataset: { day, level: String(level(total?.duration_s ?? 0)), ...(hits.has(day) ? { hit: '' } : {}), ...(future ? { future: '' } : {}) },
        on: { click: () => { if (!future) model.putDate(day); } },
      }, String(at + 1));
    });
    grid.replaceChildren(...blanks, ...days);
  }

  const stops = [model.on(render), app.i18n.onChange(render)];
  render();
  return { unmount() { for (const stop of stops) stop(); host.replaceChildren(); } };
}
