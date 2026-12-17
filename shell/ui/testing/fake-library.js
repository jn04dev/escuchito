// The library half of the fake core: `library.*`, `export.write` and `transcripts.*`, over a
// synthetic library (synthetic-data.mjs), in the shapes the real services answer
// (core/escuchito_core/library/query.py and service.py, export_service.py, app_service.py).
// `speakers.*` and `people.*` are fake-speakers.js, over the `model` this returns. It is a
// stand-in for screens and tests, not a second core. Where it is simpler than the core it
// says so:
//
// * Search understands words (every word a prefix of a word on one line, accents ignored), a
//   known person's full name, and the dates today, yesterday, hoy, ayer and YYYY-MM-DD. The
//   core's full phrase rules (weekdays, months, "3 de octubre") are not here; a lane that needs
//   them passes its own `library.search` to `createFakeCore({ handlers })`.
// * A line's speaker is its stored speaker; lines are not cut where speakers change, so each
//   line has one piece.
// * Kept audio and clips are paths under /fake-core/, where no file exists: the fake has no
//   audio. `library.audio` answers with those paths.

import { TODAY } from './synthetic-data.mjs';
import { PARTS, place, shiftDay } from './fake-days.js';

export { PARTS, place };

// A refusal: the server answers it as `"<kind>: <message>"` (rpc/server.py).
export class FakeRefusal extends Error {
  constructor(kind, message) {
    super(message);
    this.kind = kind;
  }
}
export const refuse = (kind, message) => { throw new FakeRefusal(kind, message); };

const plain = text => text.normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();

function params(given, allowed, kind = 'LibraryError') {
  if (given == null) return {};
  if (typeof given !== 'object' || Array.isArray(given)) refuse(kind, 'parameters must be an object');
  const unknown = Object.keys(given).filter(key => !allowed.includes(key));
  if (unknown.length) refuse(kind, `unknown parameter(s): ${unknown.sort().join(', ')}`);
  return given;
}
// library/service.py:59-70 `_flag` and `_number`: a value given (null included) must be a
// boolean, or a whole number in the range.
const flag = (p, name) => { const value = name in p ? p[name] : false; return typeof value === 'boolean' ? value : refuse('LibraryError', `${name} must be true or false`); };
function number(p, name, fallback, low, high) {
  const value = name in p ? p[name] : fallback;
  return Number.isInteger(value) && value >= low && value <= high ? value : refuse('LibraryError', `${name} must be a whole number from ${low} to ${high}`);
}
// library/service.py:73-82 `_day`: a day given, not null, is a real date "YYYY-MM-DD".
function day(p, name) {
  const value = p[name];
  if (value == null) return null;
  const at = typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value) ? new Date(`${value}T12:00:00Z`) : null;
  return at && !Number.isNaN(at.getTime()) && at.toISOString().slice(0, 10) === value ? value : refuse('LibraryError', `${name} must be a date "YYYY-MM-DD"`);
}
const whole = (value, name, kind) => (Number.isInteger(value) && value > 0 ? value : refuse(kind, `${name} must be a positive whole number`));

export function createLibraryService({ data, settings, push, enqueue, jobs }) {
  const recording = (id, kind = 'LibraryError') => data.recordings.find(r => r.id === id) ?? refuse(kind, `recording ${id} not found`);
  const findSpeaker = id => {
    for (const r of data.recordings) {
      const speaker = r.speakers.find(s => s.id === id);
      if (speaker) return { r, speaker };
    }
    return refuse('Refused', `speaker ${id} not found`);
  };
  const person = id => data.people.find(p => p.id === id) ?? null;
  const ref = (r, id) => { const s = r.speakers.find(one => one.id === id); return s ? { id: s.id, label: s.label, name: person(s.person_id)?.name ?? null, person_id: s.person_id } : null; };
  // days.py:79-82 `stamp_of`: an import has no recorded time, so its day, part, clock and its
  // place in the list (query.py:128 `_STAMP`) come from its import time.
  const stamp = r => (r.kind === 'ingest' ? r.created_at : r.started_at);
  const placed = r => place(stamp(r), settings().day_parts);
  const shown = (r, flag) => !r.no_speech || flag;
  const changed = () => push('library_changed', {});
  // publish.py:674-677: partial when a published part failed or stopped early, or a withheld
  // part stopped early (the synthetic library has no withheld parts and no early stops).
  const partial = r => r.segments.some(s => s.status === 'failed' || !!s.incomplete_reason) || (r.withheld ?? []).some(w => !!w.incomplete_reason);

  function item(r) {
    const live = r.speakers.filter(s => !s.merged_into);
    return {
      id: r.id, title: r.title, title_source: r.title_source,
      recorded_at: r.kind === 'ingest' ? null : r.started_at, imported_at: r.kind === 'live' ? null : r.created_at,
      recorded_time_source: { offline: 'device', ingest: 'unknown' }[r.kind] ?? 'mac', ...placed(r),
      duration_s: r.duration_s, source: r.kind === 'ingest' ? 'file' : r.kind === 'offline' || r.id % 2 ? 'omi' : 'mic',
      speakers: { count: live.length, names: live.map(s => person(s.person_id)?.name).filter(Boolean) },
      audio_kept: r.audio === 'kept', status: r.segments.every(s => s.status === 'failed') ? 'failed' : 'published',
      partial: partial(r), no_speech: r.no_speech, deleted: r.deleted,
      // query.py:211 and :108, the list and the reader: the fake's lines are always readable.
      unreadable: false,
    };
  }
  // query.py:174 `shown`: the Deleted view shows every recording, with speech or without.
  const listed = ({ deleted = false, flag = false } = {}) => data.recordings.filter(r => r.deleted === deleted && (deleted || shown(r, flag)))
    .sort((a, b) => placed(b).day.localeCompare(placed(a).day) || stamp(a).localeCompare(stamp(b)));

  function grouped(chosen) {
    const days = new Map();
    for (const r of chosen) {
      const one = item(r);
      if (!days.has(one.day)) days.set(one.day, { day: one.day, totals: { recordings: 0, duration_s: 0 }, parts: Object.fromEntries(PARTS.map(p => [p, []])) });
      const day = days.get(one.day);
      day.parts[one.part].push(one);
      day.totals.recordings += 1;
      day.totals.duration_s += one.duration_s;
    }
    return [...days.values()];
  }

  function view(r) {
    const rows = r.lines.map(line => {
      const speaker = ref(r, line.speaker_id);
      return { type: 'line', ...line, speaker_id: undefined, speaker, pieces: [{ segment_id: line.segment_id, start_s: line.start_s, end_s: line.end_s, text: line.text, speaker }] };
    });
    for (const s of r.segments.filter(one => one.status === 'failed')) {
      rows.push({ type: 'failed', segment_id: s.id, at_s: s.start_s, start_s: s.start_s, text: '[TRANSCRIPTION FAILED (audio retained)]' });
    }
    for (const note of r.notes ?? []) rows.push({ ...note });
    rows.sort((a, b) => a.start_s - b.start_s);
    for (const row of rows) { delete row.speaker_id; if (row.type !== 'line') delete row.start_s; }
    const files = r.audio === 'kept' ? r.segments.filter(s => s.status === 'transcribed')
      .map(s => ({ segment_id: s.id, path: `/fake-core/kept/${s.id}.m4a`, format: 'm4a', start_s: s.start_s, duration_s: s.duration_s })) : [];
    const { day, part, clock } = placed(r);
    const { speakers: _counted, source: _source, audio_kept: _kept, no_speech: _none, ...head } = item(r);
    return {
      ...head, kind: r.kind, day, part, clock, language: r.language, transcript_path: `/fake-core/library/${r.id}.md`,
      rows, speakers: r.speakers.filter(s => !s.merged_into).map(s => ({ ...ref(r, s.id), talk_s: s.talk_s, clip: s.clip, clip_at_s: s.clip_at_s, dismissed: s.dismissed, auto: Boolean(s.auto && s.person_id != null) })),
      speakers_status: r.speakers_status,
      speakers_reason: r.speakers_status === 'no_audio' ? 'no_audio' : r.audio === 'expired' && r.speakers_status !== 'ready' ? 'expired' : null,
      audio: { state: r.audio, player: r.audio === 'kept', files },
      // query.py recording_view: no topics (SUM-4); _unavailable_reason: while unavailable, a
      // non-empty string, else null (SUM-2).
      summary: { text: r.summary?.text ?? '', status: r.summary?.status ?? null, error: '',
        reason: r.summary?.status === 'unavailable' && typeof r.summary.reason === 'string' && r.summary.reason || null },
    };
  }

  function understand(text) {
    const parts = [];
    const taken = [];
    const free = (start, end) => !taken.some(([a, b]) => start < b && a < end);
    const lower = text.toLowerCase();
    for (const p of data.people) {
      const at = lower.indexOf(p.name.toLowerCase());
      if (at >= 0 && free(at, at + p.name.length)) { taken.push([at, at + p.name.length]); parts.push({ kind: 'person', start: at, end: at + p.name.length, text: text.slice(at, at + p.name.length), person_id: p.id, name: p.name }); }
    }
    for (const m of text.matchAll(/\S+/g)) {
      const [start, end] = [m.index, m.index + m[0].length];
      if (!free(start, end)) continue;
      const word = plain(m[0]);
      const day = { today: TODAY, hoy: TODAY, yesterday: shiftDay(TODAY, -1), ayer: shiftDay(TODAY, -1) }[word] ?? (/^\d{4}-\d{2}-\d{2}$/.test(word) ? word : null);
      // phrases.py:134-145 `_tokens`, service.py:139-147 `_part`: a words part carries the word
      // as typed, composed, its edges trimmed; a word that trims to nothing is no part.
      const typed = m[0].normalize('NFC').replace(/^[^\p{L}\p{N}_]+|[^\p{L}\p{N}_]+$/gu, '');
      if (day) parts.push({ kind: 'date', start, end, text: m[0], first: day, last: day });
      else if (typed) parts.push({ kind: 'words', start, end, text: m[0], words: typed });
    }
    return parts.sort((a, b) => a.start - b.start);
  }

  function search(p) {
    const text = typeof p.text === 'string' && p.text.length <= 1000 ? p.text : refuse('LibraryError', 'text must be a string of at most 1,000 characters');
    const [flagged, offset, limit] = [flag(p, 'show_no_speech'), number(p, 'offset', 0, 0, 10 ** 9), number(p, 'limit', 50, 1, 200)];
    const understood = understand(text);
    const words = understood.filter(part => part.kind === 'words').map(part => part.words);
    const who = understood.find(part => part.kind === 'person');
    const date = understood.find(part => part.kind === 'date');
    const inRange = r => !date || (placed(r).day >= date.first && placed(r).day <= date.last);
    const chosen = listed({ flag: flagged }).filter(inRange);
    const head = { understood, words, person: who ? { id: who.person_id, name: who.name } : null, range: date ? { first: date.first, last: date.last } : null };
    if (!words.length && !who) {
      const page = date ? chosen.slice(offset, offset + limit) : [];
      return { ...head, days: grouped(page).map(day => ({ day: day.day, count: 0, recordings: PARTS.flatMap(part => day.parts[part]).map(one => ({ ...one, count: 0, passages: [] })) })),
        total: { passages: 0, recordings: date ? chosen.length : 0, days: new Set(chosen.map(r => placed(r).day)).size * (date ? 1 : 0) },
        hit_days: date ? [...new Set(chosen.map(r => placed(r).day))] : [], next_offset: date && offset + limit < chosen.length ? offset + limit : null };
    }
    const hits = [];
    for (const r of chosen) {
      r.lines.forEach((line, at) => {
        const tokens = plain(line.text).split(/[^\p{L}\p{N}]+/u);
        const said = !who || r.speakers.find(s => s.id === line.speaker_id)?.person_id === who.person_id;
        if (said && words.every(word => tokens.some(token => token.startsWith(plain(word))))) hits.push({ r, at });
      });
    }
    const line = (r, at) => (r.lines[at] ? { segment_id: r.lines[at].segment_id, start_s: r.lines[at].start_s, end_s: r.lines[at].end_s, text: r.lines[at].text, speaker: ref(r, r.lines[at].speaker_id) } : null);
    const days = new Map();
    for (const { r, at } of hits.slice(offset, offset + limit)) {
      const one = item(r);
      if (!days.has(one.day)) days.set(one.day, { day: one.day, count: hits.filter(h => placed(h.r).day === one.day).length, recordings: [] });
      const day = days.get(one.day);
      let entry = day.recordings.find(e => e.id === r.id);
      if (!entry) day.recordings.push(entry = { ...one, count: hits.filter(h => h.r === r).length, passages: [] });
      entry.passages.push({ before: line(r, at - 1), line: line(r, at), after: line(r, at + 1) });
    }
    const hitDays = [...new Set(hits.map(h => placed(h.r).day))];
    return { ...head, days: [...days.values()], total: { passages: hits.length, recordings: new Set(hits.map(h => h.r)).size, days: hitDays.length },
      hit_days: hitDays, next_offset: offset + limit < hits.length ? offset + limit : null };
  }

  const handlers = {
    'library.days': given => {
      const p = params(given, ['before', 'limit', 'show_no_speech', 'deleted']);
      const [before, limit] = [day(p, 'before'), number(p, 'limit', 14, 1, 366)];
      const all = listed({ deleted: flag(p, 'deleted'), flag: flag(p, 'show_no_speech') }).filter(r => !before || placed(r).day < before);
      const dayList = [...new Set(all.map(r => placed(r).day))];
      const picked = new Set(dayList.slice(0, limit));
      return { days: grouped(all.filter(r => picked.has(placed(r).day))), next_before: dayList.length > limit ? dayList[limit - 1] : null, today: TODAY };
    },
    'library.calendar': given => {
      const p = params(given, ['month', 'show_no_speech']);
      // library/service.py:109, query.py:249-253: a month absent or null is this month; any
      // other is "YYYY-MM".
      const month = p.month ?? TODAY.slice(0, 7);
      if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(month)) refuse('LibraryError', 'month must be "YYYY-MM"');
      const totals = new Map();
      // library/service.py:102-104: `show_no_speech` checked by `_flag`, as library.days does.
      for (const r of listed({ flag: flag(p, 'show_no_speech') }).filter(one => placed(one).day.startsWith(month))) {
        const day = placed(r).day;
        const entry = totals.get(day) ?? { day, recordings: 0, duration_s: 0 };
        entry.recordings += 1;
        entry.duration_s += r.duration_s;
        totals.set(day, entry);
      }
      return { month, days: [...totals.values()].sort((a, b) => a.day.localeCompare(b.day)), today: TODAY };
    },
    'library.search': given => search(params(given, ['text', 'show_no_speech', 'offset', 'limit'])),
    'library.recording': given => view(recording(whole(params(given, ['id']).id, 'id', 'LibraryError'))),
    'library.audio': given => {
      const r = recording(whole(given?.session_id, 'session_id', 'ValueError'), 'ValueError');
      return { session_id: r.id, duration_s: r.duration_s, files: view(r).audio.files.map(({ format: _f, ...file }) => file) };
    },
    'library.retry_summary': given => {
      const r = recording(whole(given?.id, 'id', 'ValueError'), 'ValueError');
      // summary_analysis.py:389, :397-409 `check_retry`: not in Deleted; a summary pending, or
      // filtered, incomplete, refused, unavailable or error (RETRYABLE).
      if (r.deleted) refuse('ValueError', 'Restore this recording before retrying its summary');
      if (!['pending', 'filtered', 'incomplete', 'refused', 'unavailable', 'error'].includes(r.summary?.status)) refuse('ValueError', 'this summary has nothing to retry');
      r.summary.status = 'pending';
      changed();
      return { id: r.id, analysis_status: 'pending' };
    },
    'library.retry_part': given => {
      const id = whole(given?.segment_id, 'segment_id', 'ValueError');
      const segment = data.recordings.flatMap(r => r.segments).find(s => s.id === id) ?? refuse('ValueError', `segment ${id} not found`);
      if (segment.status !== 'failed') refuse('ValueError', 'only a failed part can be retried');
      segment.status = 'captured';
      return { command_id: enqueue('retry_segment', { segment_id: id }) };
    },
    'export.write': given => {
      // export_service.py `parse`, then a job of kind `export`.
      if (given === null || typeof given !== 'object' || Array.isArray(given)) refuse('ExportError', 'parameters must be an object');
      const p = params(given, ['ids', 'format', 'names', 'timestamps'], 'ExportError');
      if (!Array.isArray(p.ids) || !p.ids.length || !p.ids.every(id => Number.isInteger(id)) || new Set(p.ids).size !== p.ids.length) refuse('ExportError', 'ids must be a list of recording ids, each once');
      if (!['markdown', 'text'].includes(p.format)) refuse('ExportError', 'format must be one of: markdown, text');
      for (const flag of ['names', 'timestamps']) if (flag in p && typeof p[flag] !== 'boolean') refuse('ExportError', `${flag} must be true or false`);
      return { job_id: jobs.submit('export', job => {
        const files = [];
        const failed = [];
        p.ids.forEach((id, at) => {
          const r = data.recordings.find(one => one.id === id);
          if (!r || r.deleted) failed.push({ id, code: r ? 'deleted' : 'not_found', error: r ? 'the recording is in Deleted' : 'not found' });
          else files.push({ id, path: `/fake-core/export/${r.title} - ${id}.${p.format === 'markdown' ? 'md' : 'txt'}` });
          job.progress({ done: at + 1, total: p.ids.length });
        });
        return { folder: '/fake-core/export', files, failed };
      }) };
    },
    'transcripts.review': given => {
      const r = recording(given?.id, 'AppError');
      if (!['delete', 'restore', 'retry'].includes(given.action)) refuse('AppError', 'unknown review action');
      if (given.action === 'delete') {
        if (r.status === 'open' || r.status === 'ended') refuse('AppError', 'Conversation is still active');
        if ((r.segments ?? []).some(s => ['recording', 'captured', 'transcribing'].includes(s.status))) refuse('AppError', 'Conversation audio is still being processed');
      }
      if (given.action === 'retry') { if (r.summary) r.summary.status = 'pending'; }
      else { r.deleted = given.action === 'delete'; r.deleted_at = r.deleted ? `${TODAY}T15:40:00-07:00` : null; }
      changed();
      return { deleted: r.deleted, deleted_at: r.deleted_at ?? null, analysis_status: r.summary?.status ?? null, summary: r.summary?.text ?? '' };
    },
    'transcripts.batch': given => {
      // app_service.py:590-593: 1 to 10,000 ids, each a whole number above 0, and delete or restore.
      const ids = Array.isArray(given?.ids) && given.ids.length >= 1 && given.ids.length <= 10_000 && given.ids.every(id => Number.isInteger(id) && id > 0)
        && ['delete', 'restore'].includes(given.action) ? given.ids : refuse('AppError', 'Batch requires conversation IDs and delete or restore');
      const results = [...new Set(ids)].map(id => { try { handlers['transcripts.review']({ id, action: given.action }); return { id, ok: true }; } catch (error) { return { id, ok: false, error: error.message }; } });
      return { results, succeeded: results.filter(x => x.ok).length, failed: results.filter(x => !x.ok).length };
    },
    'transcripts.empty_deleted': () => {
      const gone = data.recordings.filter(r => r.deleted);
      data.recordings = data.recordings.filter(r => !r.deleted);
      if (gone.length) changed();
      return { trashed: gone.length, failed: 0, errors: [], preserved_external: 0 };
    },
  };
  const model = { data, settings, recording, findSpeaker, person, changed };
  return { handlers, model, deletedCount: () => data.recordings.filter(r => r.deleted).length };
}
