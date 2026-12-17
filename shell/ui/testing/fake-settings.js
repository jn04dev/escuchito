// settings.set's check in the fake core (fake-app.js), as the core's settings.py `validate`
// makes it: the current settings with the new values on top, every field the core refuses
// refused with its words. `checkSettings(current, values)` returns the settings to keep.
import { refuse } from './fake-library.js';

const SPEECH_MODEL = 'parakeet-ultra-Q8_0';
const CHOICES = { language: ['en', 'es'], appearance: ['system', 'light', 'dark'], source: ['mic', 'omi'], audio_retention_days: [30, 90, 365, null] };
const BOOLEANS = ['onboarding_complete', 'consent_accepted', 'standby_enabled', 'suggest_names', 'notice_1_0_0_shown', 'auto_approve_speakers', 'auto_update_when_idle'];
const HHMM = /^([01]\d|2[0-3]):[0-5]\d$/;
const whole = value => Number.isInteger(value) && typeof value === 'number';

// LIB-5 (settings.py `_day_parts`): four "HH:MM" starts, Morning first, each later than the
// one before on the clock counted from Morning, so Night may start after midnight.
function checkDayParts(parts) {
  if (!Array.isArray(parts) || parts.length !== 4 || !parts.every(p => typeof p === 'string' && HHMM.test(p))) refuse('ValueError', 'day_parts must be four "HH:MM" start times');
  const minutes = parts.map(p => Number(p.slice(0, 2)) * 60 + Number(p.slice(3)));
  const offsets = minutes.map(m => (((m - minutes[0]) % 1440) + 1440) % 1440);
  if (offsets.some((offset, at) => at > 0 && offsets[at - 1] >= offset)) refuse('ValueError', 'day_parts must run Morning, Afternoon, Evening, Night in order');
}

// settings.set as the core checks it (settings.py `validate`, over the current settings with
// the new values on top): every field the core refuses is refused here, with its words.
// `speaker_threshold`: a number from 0.7 to 1.1 (settings.py `_speaker_threshold`, SPK-14).
export function checkSettings(current, values) {
  if (!values || typeof values !== 'object' || Array.isArray(values)) refuse('AppError', 'settings.set requires values object');
  const unknown = Object.keys(values).filter(key => !(key in current));
  if (unknown.length) refuse('ValueError', `unknown setting(s): ${unknown.sort().join(', ')}`);
  const data = { ...current, ...values };
  for (const key of BOOLEANS) if (typeof data[key] !== 'boolean') refuse('ValueError', `${key} must be a boolean`);
  if (!whole(data.deleted_retention_days) || data.deleted_retention_days < 0 || data.deleted_retention_days > 3650) refuse('ValueError', 'Deleted retention must be 0 to 3650 whole days');
  if (!(data.audio_retention_days === null || whole(data.audio_retention_days)) || !CHOICES.audio_retention_days.includes(data.audio_retention_days)) refuse('ValueError', 'audio_retention_days must be 30, 90, 365 or null (forever)');
  const floor = data.disk_free_floor_gb;
  if (typeof floor !== 'number' || !Number.isFinite(floor) || floor < 0 || floor > 10000) refuse('ValueError', 'disk_free_floor_gb must be a number from 0 to 10000');
  for (const key of ['language', 'appearance', 'source']) if (!CHOICES[key].includes(data[key])) refuse('ValueError', `${key} must be one of ${CHOICES[key].join(', ')}`);
  if (typeof data.transcripts_dir !== 'string') refuse('ValueError', 'transcripts_dir must be a string');
  if (data.model !== SPEECH_MODEL) refuse('ValueError', `model must be '${SPEECH_MODEL}'`);
  if (!whole(data.onboarding_step) || data.onboarding_step < 0) refuse('ValueError', 'onboarding_step must be a non-negative integer');
  if (!Array.isArray(data.watch_folders) || !data.watch_folders.every(folder => typeof folder === 'string')) refuse('ValueError', 'watch_folders must be a list of strings');
  if (!Array.isArray(data.usb_recorders) || !data.usb_recorders.every(r => r && typeof r === 'object' && !Array.isArray(r) && typeof r.volume_uuid === 'string' && r.volume_uuid.trim() && typeof r.label === 'string' && r.label.trim())) {
    refuse('ValueError', 'usb_recorders must be a list of recorder objects');
  }
  checkDayParts(data.day_parts);
  if (!(typeof data.speaker_threshold === 'number' && data.speaker_threshold >= 0.7 && data.speaker_threshold <= 1.1)) {
    refuse('ValueError', 'speaker_threshold must be a number from 0.7 to 1.1');
  }
  return data;
}
