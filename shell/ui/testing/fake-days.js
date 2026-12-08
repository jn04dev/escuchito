// The fake core's day placement (LIB-5), as library/days.py `place` makes it: a recording's
// logical day, its part of the day and its clock. fake-library.js places the list, the reader
// and the search with it, reads the search's dates with `shiftDay`, and exports `place` and
// `PARTS` as before.
import { DAY_PARTS } from './synthetic-data.mjs';

export const PARTS = Object.freeze(['morning', 'afternoon', 'evening', 'night']);

const minutes = clock => Number(clock.slice(0, 2)) * 60 + Number(clock.slice(3, 5));
export function shiftDay(day, by) {
  const date = new Date(`${day}T12:00:00Z`);
  date.setUTCDate(date.getUTCDate() + by);
  return date.toISOString().slice(0, 10);
}

// LIB-5 (library/days.py `place`): a day runs from Morning's start to the next, so a time
// before it belongs to the day before; its part is the last whose start, counted on the clock
// from Morning, it has reached (Night may start after midnight).
export function place(startedAt, dayParts = DAY_PARTS) {
  const clock = startedAt.slice(11, 16);
  const at = minutes(clock);
  const starts = dayParts.map(minutes);
  const fromMorning = value => (((value - starts[0]) % 1440) + 1440) % 1440;
  const day = at >= starts[0] ? startedAt.slice(0, 10) : shiftDay(startedAt.slice(0, 10), -1);
  return { day, part: PARTS[starts.filter(start => fromMorning(start) <= fromMorning(at)).length - 1], clock };
}
