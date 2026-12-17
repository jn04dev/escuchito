// A made-up library for the fake core: invented sentences from a small vocabulary, invented
// placeholder names, no audio, and nothing from a real recording. It is built from a fixed
// seed, so every build is the same, and `createLibrary()` returns a fresh copy each call (the
// fake core changes its copy). The clock stands at NOW, a Friday afternoon.
//
// A recording here is in the core's terms: its wall-clock start (`started_at`, the Mac's local
// time, LIB-5), its kind (`live`, `offline` from the pendant, `ingest` an import), segments,
// lines on the session clock, speakers, the state of its kept audio and of its summary. The
// fake core (fake-library.js) turns it into the shapes of spec appendix B. A few recordings
// carry the cases a screen must show: speakers named, unnamed, suggested (an offer left on a
// named speaker too, which no screen shows; offers the core hides: of a merged speaker, and of
// a person with no saved voice) and failed; a failed
// part; no speech; Deleted; an import; the pendant's clock; each summary state; expired audio;
// a long transcript; Spanish; one at 01:30, which belongs to the day before (LIB-5); and 190,
// which holds each of the seven non-speech rows (SAT-33).

export const NOW = '2026-11-20T15:40:00';
export const TODAY = '2026-11-20';
export const DAY_PARTS = Object.freeze(['04:00', '12:00', '17:00', '22:00']);
// Each person with the count of their saved voices (voiceprints, all of the current model).
export const PEOPLE = Object.freeze([
  { id: 1, name: 'Ana Prueba', voiceprints: 1 }, { id: 2, name: 'Leo Ejemplo', voiceprints: 1 },
  { id: 3, name: 'Mara Muestra', voiceprints: 1 }, { id: 4, name: 'Teo Ensayo', voiceprints: 0 },
]);
export const PENDANT = Object.freeze({
  address: '0A1B2C3D-0000-4000-8000-00000000F00D', name: 'Test pendant', battery: 72,
  storage_files: 2, storage_bytes: 3_400_000, last_seen_at: '2026-11-20T15:31:00-07:00',
  // What the storage guard writes for those readings (pipeline/storage_guard.py): 2 files is
  // below every tier, nothing refused, seen minutes ago.
  storage_pressure_tier: 'normal', storage_health: 'healthy', storage_staleness: 'fresh',
});

const WORDS = {
  en: {
    things: ['the tomato seedlings', 'the bakery order', 'the bicycle brakes', 'the kitchen shelves', 'the market stall',
      'the rain gutters', 'the choir songs', 'the lentil recipe', 'the paint samples', 'the bus timetable',
      'the library books', 'the garden fence', 'the picnic plan', 'the window boxes', 'the spare keys'],
    when: ['on Monday', 'on Tuesday', 'at the weekend', 'next week', 'tomorrow morning', 'after lunch'],
    lines: ['We could move {thing} to {when}.', 'Then {thing} needs another look {when}.', 'I wrote down three ideas about {thing}.',
      'Let us check {thing} again {when}.', 'Did anyone bring the list for {thing}?', 'That works, as long as {thing} is ready {when}.',
      'The second option for {thing} seems simpler.', 'I can ask about {thing} {when}.', 'Fine, we leave {thing} as it is for now.'],
    titles: ['Notes on {thing}', 'Planning {thing}', 'A word about {thing}', 'Sorting out {thing}'],
    summary: 'A short talk about {thing}. The next step is {when}.',
  },
  es: {
    things: ['las plántulas de tomate', 'el pedido de la panadería', 'los frenos de la bici', 'las repisas de la cocina',
      'el puesto del mercado', 'las canaletas', 'las canciones del coro', 'la receta de lentejas', 'las muestras de pintura'],
    when: ['el lunes', 'el martes', 'el fin de semana', 'la próxima semana', 'mañana temprano', 'después de comer'],
    lines: ['Podemos dejar {thing} para {when}.', 'Hay que revisar {thing} {when}.', 'Anoté tres ideas sobre {thing}.',
      'Vuelvo a mirar {thing} {when}.', '¿Alguien trajo la lista para {thing}?', 'Me parece bien, si {thing} está listo {when}.'],
    titles: ['Notas sobre {thing}', 'Planes para {thing}', 'Una charla sobre {thing}'],
    summary: 'Una charla corta sobre {thing}. Lo siguiente es {when}.',
  },
};

// A small seeded generator (mulberry32), so the library is the same on every build.
function random(seed) {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6D2B79F5) >>> 0;
    let x = state;
    x = Math.imul(x ^ (x >>> 15), x | 1);
    x ^= x + Math.imul(x ^ (x >>> 7), x | 61);
    return ((x ^ (x >>> 14)) >>> 0) / 4294967296;
  };
}

const fill = (text, values) => text.replace(/\{(\w+)\}/g, (_, key) => values[key]);
const upperFirst = text => text[0].toUpperCase() + text.slice(1);
const pad = n => String(n).padStart(2, '0');

function dayBefore(day, count) {
  const date = new Date(`${day}T12:00:00Z`);
  date.setUTCDate(date.getUTCDate() - count);
  return date.toISOString().slice(0, 10);
}

// Lines and the speaker of each, `count` of them across `duration_s`, in one segment or several.
function speech(rand, language, thing, { count, duration_s, segments, speakers }) {
  const words = WORDS[language];
  const step = duration_s / count;
  return Array.from({ length: count }, (_, at) => {
    const start_s = Math.round(at * step * 10) / 10;
    const segment = segments[Math.min(segments.length - 1, Math.floor(start_s / (duration_s / segments.length)))];
    const when = words.when[Math.floor(rand() * words.when.length)];
    const text = upperFirst(fill(words.lines[Math.floor(rand() * words.lines.length)], { thing, when }));
    const speaker = speakers.length ? speakers[(at + Math.floor(rand() * 2)) % speakers.length].id : null;
    return { segment_id: segment.id, start_s, end_s: Math.round((start_s + Math.min(step, 12)) * 10) / 10, text, speaker_id: speaker };
  });
}

// What makes some recordings special (the cases above), by id; every other is plain.
const CASES = {
  101: { audio: 'kept', speakers: [{ person_id: 1 }, { person_id: 2, suggestion: { person_id: 3, score: 0.55 } }, { suggestion: { person_id: 3, score: 0.82 } }], summary: 'ready' },
  102: { audio: 'kept', speakers: [{}, {}, { suggestion: { person_id: 3, score: 0.71 } }, { dismissed: true }], summary: 'filtered' },
  103: { audio: 'kept', speakers_status: 'failed', summary: 'ready' },
  104: { audio: 'kept', speakers: [{ person_id: 4 }, { suggestion: { person_id: 4, score: 0.6 } }, { merged_into: 1042, suggestion: { person_id: 3, score: 0.66 } }], failed_part: true, summary: 'incomplete' },
  105: { no_speech: true, summary: null },
  106: { deleted: true },
  107: { kind: 'ingest', summary: 'ready' },
  108: { kind: 'offline', summary: 'ready' },
  109: { summary: 'refused' },
  110: { audio: 'expired', speakers: [{ person_id: 2 }, {}], summary: 'ready' },
  111: { lines: 320, duration_s: 5400, segments: 3, audio: 'kept', speakers: [{ person_id: 1 }, { person_id: 3 }, {}], summary: 'ready' },
  112: { language: 'es', audio: 'kept', speakers: [{}, { person_id: 4, auto: true }], summary: 'ready' },
  113: { audio: 'kept', speakers_status: 'pending', summary: 'pending' },
  114: { summary: 'unavailable', summary_reason: 'appleIntelligenceNotEnabled' },
  115: { at: '01:30', summary: 'ready' },
  199: { deleted: true, speakers: [{ person_id: 2 }, {}], summary: 'refused' },
};

function recording(id, rand, day, time) {
  const special = CASES[id] ?? {};
  const language = special.language ?? (rand() < 0.2 ? 'es' : 'en');
  const words = WORDS[language];
  const thing = words.things[Math.floor(rand() * words.things.length)];
  const when = words.when[Math.floor(rand() * words.when.length)];
  const duration_s = special.duration_s ?? Math.round(300 + rand() * 1500);
  const kind = special.kind ?? 'live';
  const audio = special.audio ?? 'never';
  const count = special.segments ?? (special.failed_part ? 2 : 1);
  const segments = Array.from({ length: count }, (_, at) => ({
    id: id * 10 + at + 1, seq: at, start_s: Math.round((duration_s / count) * at), duration_s: Math.round(duration_s / count),
    status: special.failed_part && at === 1 ? 'failed' : 'transcribed',
  }));
  const speakers = (special.speakers ?? []).map((spec, at) => ({
    id: id * 10 + at + 1, label: at + 1, person_id: spec.person_id ?? null, talk_s: Math.round(duration_s / (at + 2)),
    clip: audio === 'kept' || audio === 'expired' ? `/fake-core/clips/${id * 10 + at + 1}.m4a` : null, clip_at_s: 12 + at * 40,
    dismissed: !!spec.dismissed, suggestion: spec.suggestion ?? null, merged_into: spec.merged_into ?? null,
    auto: !!spec.auto,
  }));
  const spoken = special.failed_part ? segments.slice(0, 1) : segments;
  const lines = special.no_speech ? [] : speech(rand, language, thing, {
    count: special.lines ?? 6 + Math.floor(rand() * 9), duration_s: special.failed_part ? duration_s / 2 : duration_s, segments: spoken,
    speakers: speakers.filter(s => !s.merged_into),
  });
  const summary = special.summary === undefined ? 'ready' : special.summary;
  return {
    id, kind, language, duration_s, segments, speakers, lines, audio,
    title: upperFirst(fill(words.titles[Math.floor(rand() * words.titles.length)], { thing })),
    title_source: id % 7 === 0 ? 'user' : 'model',
    started_at: `${special.at ? dayBefore(day, -1) : day}T${special.at ?? time}:00`,
    created_at: kind === 'live' ? null : `${day}T${pad(Math.min(23, Number(time.slice(0, 2)) + 1))}:05:00`,
    no_speech: !!special.no_speech, deleted: !!special.deleted,
    speakers_status: special.speakers_status ?? (speakers.length ? 'ready' : audio === 'never' ? 'no_audio' : 'none'),
    summary: summary === null ? null : { status: summary, text: ['ready', 'filtered', 'incomplete'].includes(summary) ? fill(words.summary, { thing, when }) : '',
      reason: special.summary_reason ?? null },
  };
}

// About 35 recordings over the 24 days up to TODAY: none on some days, up to three on others,
// and today's only before NOW.
function recordings() {
  const rand = random(16_2026);
  const out = [];
  let id = 101;
  const times = ['07:45', '09:12', '10:30', '12:40', '14:05', '16:20', '18:10', '20:45', '22:30'];
  for (let back = 0; back < 24; back += 1) {
    const count = back === 0 ? 3 : back % 5 === 3 ? 0 : 1 + Math.floor(rand() * 3);
    const day = dayBefore(TODAY, back);
    const open = back === 0 ? times.filter(time => time < NOW.slice(11, 16)) : times;
    const picked = [...open].sort(() => rand() - 0.5).slice(0, count).sort();
    for (const time of picked) out.push(recording(id++, rand, day, time));
  }
  // One more in Deleted, with speakers (one named), from a seed of its own so the run above
  // stays as it was: an edit of a recording in Deleted is refused (speakers/edits.py:118), and
  // the people list does not count it (people.py:76-84).
  out.push(recording(199, random(199), dayBefore(TODAY, 3), '18:10'));
  out.push(rowTypes());
  return out;
}

// SAT-33: a recording holding each of the seven non-speech rows, built by hand. Its parts (with
// where the core's rows come from: a part's source, when it started where that is not its place
// on the session clock, a part cut short or withheld, a marker) are those of sequences.json's
// store, and `notes` are the rows the core makes of them, as library/body.py `rows` writes
// them, each with its place among the lines (`start_s`, which the reader is not given). No
// audio was kept; its summary is incomplete with no text ("No summary yet", SUM-5).
function rowTypes() {
  const said = [[1901, 2, 'We could move the paint samples to next week.'], [1901, 30, 'I wrote down three ideas about the paint samples.'],
    [1901, 64, 'Then the paint samples need another look tomorrow morning.'], [1901, 95, 'Fine, we leave the paint samples as they are for now.'],
    [1903, 121, 'Did anyone bring the list for the window boxes?'], [1903, 150, 'The second option for the window boxes seems simpler.'],
    [1903, 180, 'I can ask about the window boxes after lunch.']];
  const withheld = (type, seq, reason, duration_s, text, start_s) => ({ type, text, seq, reason, retained: false, duration_s, start_s });
  return {
    id: 190, kind: 'live', language: 'en', duration_s: 270, audio: 'never', speakers: [], speakers_status: 'no_audio',
    title: 'Notes on the paint samples', title_source: 'model', started_at: '2026-11-05T10:00:00', created_at: null,
    no_speech: false, deleted: false, summary: { status: 'incomplete', text: '' },
    segments: [
      { id: 1901, seq: 0, start_s: 0, duration_s: 120, status: 'transcribed', markers: [[50, '2026-11-05T10:00:50']] },
      { id: 1902, seq: 1, start_s: 120, duration_s: 30, status: 'gated', wall_s: 150, withheld_reason: 'no speech found' },
      { id: 1903, seq: 2, start_s: 120, duration_s: 90, status: 'transcribed', source: 'omi', wall_s: 300, incomplete_reason: 'the pendant disconnected early' },
      { id: 1904, seq: 3, start_s: 210, duration_s: 0.4, status: 'discarded', wall_s: 390, withheld_reason: 'too short to transcribe' },
      { id: 1905, seq: 4, start_s: 210, duration_s: 60, status: 'failed', source: 'omi', wall_s: 390 },
    ],
    lines: said.map(([segment_id, start_s, text]) => ({ segment_id, start_s, end_s: start_s + 8, text, speaker_id: null })),
    notes: [
      { type: 'marked', segment_id: 1901, at_s: 50, wall_clock: '2026-11-05T10:00:50', text: '[MARKED 10:00:50]', start_s: 50 },
      withheld('quarantined', 1, 'no speech found', 30, '[QUARANTINED: no speech found (audio no longer present, 30s)]', 119.997),
      { type: 'paused', text: '[PAUSED]', start_s: 119.998 },
      { type: 'source', source: 'omi', text: '[SOURCE omi]', start_s: 119.999 },
      { type: 'incomplete', segment_id: 1903, at_s: 120, reason: 'the pendant disconnected early', text: '[the pendant disconnected early]', start_s: 120 },
      withheld('discarded', 3, 'too short to transcribe', 0.4, '[DISCARDED: too short to transcribe (audio not retained, 0.4s)]', 209.999),
    ],
  };
}

export function createLibrary({ empty = false } = {}) {
  return {
    people: empty ? [] : PEOPLE.map(person => ({ ...person })),
    recordings: empty ? [] : recordings(),
  };
}
