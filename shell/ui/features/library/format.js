// The library's words for dates, times and lengths, built from what the core said.
//
// Every date the core gives is a logical day "YYYY-MM-DD" or a stored wall-clock stamp
// ("YYYY-MM-DDTHH:MM..."): its date and clock are read as written, never through the
// window's time zone, so a change of the Mac's time zone moves nothing (LIB-5, SAT-15).
// Weekday and month names come from Intl in the app's language (`locale`, from core/i18n.js).
// `ctx` is `{ t, locale, today }`: the library's translator, the locale, and the logical day
// the core called today (library.days and library.calendar answer it).

const WALL = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?/;
const upperFirst = text => (text ? text[0].toLocaleUpperCase() + text.slice(1) : text);

// { year, month, day, clock } of a day or a stamp, as written; null when it is not one.
export function wall(stamp) {
  const match = WALL.exec(String(stamp ?? ''));
  if (!match) return null;
  const [, year, month, day, hours, minutes] = match;
  return { year: Number(year), month: Number(month), day: Number(day), iso: `${year}-${month}-${day}`, clock: hours ? `${hours}:${minutes}` : null };
}

// Names for one day of the calendar, in the app's language. The date is built at noon UTC
// and read in UTC, so no time zone can move it to another day.
const namers = new Map();
function names(locale) {
  if (!namers.has(locale)) {
    const as = options => new Intl.DateTimeFormat(locale, { timeZone: 'UTC', ...options });
    namers.set(locale, { weekday: as({ weekday: 'long' }), short: as({ weekday: 'short' }), month: as({ month: 'long' }), monthShort: as({ month: 'short' }) });
  }
  return namers.get(locale);
}
function parts(iso, locale) {
  const at = wall(iso);
  const noon = new Date(Date.UTC(at.year, at.month - 1, at.day, 12));
  const n = names(locale);
  return { year: at.year, month: at.month, day: at.day, weekday: n.weekday.format(noon), weekdayShort: n.short.format(noon),
    monthName: n.month.format(noon), monthShort: n.monthShort.format(noon) };
}
const daysIn = (year, month) => new Date(Date.UTC(year, month, 0)).getUTCDate();
const shift = (iso, by) => { const at = wall(iso); return new Date(Date.UTC(at.year, at.month - 1, at.day + by, 12)).toISOString().slice(0, 10); };

// "Tuesday 10 November", with the year when it is not today's ("... 2025").
function longDay(p, { t }, { year }) {
  const values = { weekday: p.weekday, day: p.day, month: p.monthName, year: p.year };
  return year ? t('dateDayYear', values) : t('dateDay', values);
}

// The words of a range of logical days, first and last included (a search's date chip).
export function rangeText(first, last, ctx) {
  const a = parts(first, ctx.locale);
  const b = parts(last, ctx.locale);
  const thisYear = wall(ctx.today)?.year;
  const showYear = a.year !== b.year || b.year !== thisYear;
  if (first === last) return upperFirst(longDay(a, ctx, { year: showYear }));
  const wholeMonth = a.year === b.year && a.month === b.month && a.day === 1 && b.day === daysIn(b.year, b.month);
  if (wholeMonth) {
    const values = { day: b.day, month: b.monthName, year: b.year };
    const to = showYear ? ctx.t('dateMonthDayYear', values) : ctx.t('dateMonthDay', values);
    return upperFirst(ctx.t('dateRange', { from: a.day, to }));
  }
  const from = a.year !== b.year ? longDay(a, ctx, { year: true })
    : a.month !== b.month ? longDay(a, ctx, { year: false })
      : ctx.t('dateWeekdayDay', { weekday: a.weekday, day: a.day });
  return upperFirst(ctx.t('dateRange', { from, to: longDay(b, ctx, { year: showYear }) }));
}

// One chip of what the search understood (library.search `understood`, PD-3).
export function chipText(part, ctx) {
  if (part.kind === 'date') return rangeText(part.first, part.last, ctx);
  if (part.kind === 'person') return String(part.name ?? part.text);
  const words = String(part.words ?? part.text);
  return String(part.text ?? '').startsWith('"') ? `“${words}”` : words;
}

// A day's heading in Recent and the results: Today, Yesterday, or its weekday and date.
export function dayHeading(day, ctx) {
  if (day === ctx.today) return ctx.t('today');
  if (day === shift(ctx.today, -1)) return ctx.t('yesterday');
  return rangeText(day, day, ctx);
}

// The date badge of a day: its short weekday and its number.
export function dayBadge(day, ctx) {
  const p = parts(day, ctx.locale);
  return { weekday: p.weekdayShort.replace(/\.$/, '').toLocaleUpperCase(ctx.locale), day: String(p.day) };
}

// A stored stamp's date in short form, "Fri 20 Nov", in the app's language.
export function shortDate(stamp, ctx) {
  const at = wall(stamp);
  if (!at) return '';
  const p = parts(at.iso, ctx.locale);
  return ctx.t('dateShort', { weekday: p.weekdayShort.replace(/\.$/, ''), day: p.day, month: p.monthShort.replace(/\.$/, '') });
}

// The month a calendar shows, "November 2026".
export function monthHeading(month, ctx) {
  const p = parts(`${month}-01`, ctx.locale);
  return upperFirst(ctx.t('monthYear', { month: p.monthName, year: p.year }));
}

// A length in seconds: "42 s", "26 min", "1 h", "1 h 12 min".
export function durationText(seconds, t) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  if (total < 60) return t('durationSeconds', { seconds: total });
  const minutes = Math.round(total / 60);
  if (minutes < 60) return t('durationMinutes', { minutes });
  const [hours, rest] = [Math.floor(minutes / 60), minutes % 60];
  return rest ? t('durationHours', { hours, minutes: rest }) : t('durationHoursOnly', { hours });
}

// A time inside a recording, from its start: "4:05", "1:02:09".
export function offsetText(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  const [h, m, s] = [Math.floor(total / 3600), Math.floor((total % 3600) / 60), total % 60];
  const pad = n => String(n).padStart(2, '0');
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

export { shift as shiftDay };
