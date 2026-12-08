// Times and dates as the reader writes them, in the app's language.
//
// * `clock(seconds)`: a time on the session clock, "M:SS", or "H:MM:SS" from an hour on (the
//   plain-text export's `_clock`, so a turn's time reads as in the reading copy).
// * `datedLines(recording, t)`: LIB-7. When it was recorded and when it was imported, and
//   whose clock the recorded time is: the Mac's, the pendant's (which can be wrong, lessons
//   L16 and L21) or unknown for an imported file. A recording shows the dates it has: an
//   import has no recorded date, a live recording no separate import date. A stored time is
//   read as written, its offset dropped and never applied (LIB-5), as the export reads it.
// * `duration(seconds, t)`: "9 min", "1 h 30 min", "40 s".

export function clock(seconds) {
  const s = Math.max(0, Math.floor(Number(seconds) || 0));
  const two = n => String(n).padStart(2, '0');
  return s >= 3600 ? `${Math.floor(s / 3600)}:${two(Math.floor((s % 3600) / 60))}:${two(s % 60)}` : `${Math.floor(s / 60)}:${two(s % 60)}`;
}

const weekdays = t => [t('monday'), t('tuesday'), t('wednesday'), t('thursday'), t('friday'), t('saturday'), t('sunday')];
const months = t => [t('january'), t('february'), t('march'), t('april'), t('may'), t('june'), t('july'), t('august'),
  t('september'), t('october'), t('november'), t('december')];

const WALL = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})/;

// "Friday 20 November 2026, 14:05" from a stored wall-clock time; null if it is not one.
export function when(stored, t) {
  const match = WALL.exec(String(stored ?? ''));
  if (!match) return null;
  const [, year, month, day, hours, minutes] = match;
  const weekday = (new Date(Date.UTC(Number(year), Number(month) - 1, Number(day))).getUTCDay() + 6) % 7;
  return t('when', { weekday: weekdays(t)[weekday], day: Number(day), month: months(t)[Number(month) - 1], year, clock: `${hours}:${minutes}` });
}

export function datedLines(recording, t) {
  const recorded = when(recording.recorded_at, t);
  const imported = when(recording.imported_at, t);
  const lines = [];
  if (recorded) {
    lines.push(recording.recorded_time_source === 'device' ? t('recordedPendant', { when: recorded })
      : recording.recorded_time_source === 'mac' ? t('recordedMac', { when: recorded }) : t('recorded', { when: recorded }));
  }
  if (imported) lines.push(recorded ? t('imported', { when: imported }) : t('importedOnly', { when: imported }));
  return lines;
}

export function duration(seconds, t) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (s < 60) return t('seconds', { seconds: s });
  const minutes = Math.round(s / 60);
  return minutes < 60 ? t('minutes', { minutes }) : t('hours', { hours: Math.floor(minutes / 60), minutes: minutes % 60 });
}
