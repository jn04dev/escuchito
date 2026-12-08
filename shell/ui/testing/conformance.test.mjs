// The fake core agrees with the core: the synthetic requests of conformance/cases.json run
// through the fake here, and through the real core's handlers in conformance/core_answers.py,
// whose answers conformance/core-answers.json keeps (those of the sequence TABLES, the answer
// file beside each). Each must agree on accepted or refused, the reply's field names,
// and the kinds of the jobs it started; each day placement on the day, the part and the clock;
// each capture transition (a state, then command steps) on what `status` says after each step
// and whether a setting refused while busy is accepted. The last test runs the core's half
// again and checks the kept answers are what it says now (set ESCUCHITO_CORE_PYTHON
// to the core's Python environment to run it). A kept answer whose reply
// fields are those of the core's settings.get (kept once, as settings_fields) says
// "fields": "settings". A sequence step of the reader, the list or the search also agrees on
// its reply's whole key tree, every value's JSON type at every depth (conformance/
// tree-answers.json; `tree` and `misfits` below say what is compared).
//
// The fake's documented simplifications (no audio files, search by words, lines not cut at
// speaker changes) are not cases here.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { createFakeCore, SETTINGS } from './fake-core.js';
import { place } from './fake-library.js';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const FOLDER = path.join(HERE, 'conformance');
const read = name => JSON.parse(fs.readFileSync(path.join(FOLDER, name), 'utf8'));
const CASES = read('cases.json');
const MORE = read('sequences.json');
const CORE = read('core-answers.json');
const KEPT = read('sequence-answers.json');
// Each table of sequences and the file of its kept answers (core_answers.py TABLES), and every
// sequence with its kept answer, in that order. A sequence step `{"job": <id>}` runs that held
// job's work to its end and is compared on the state it ends in (core_answers.py `Jobs`).
const TABLES = [['sequences.json', 'sequence-answers.json'], ['speaker-sequences.json', 'speaker-answers.json'],
  ['people-sequences.json', 'people-answers.json']];
const SEQUENCES = TABLES.flatMap(([table]) => read(table).sequences);
const TREES = new Map(read('tree-answers.json').trees.map(({ name, tree }) => [name, tree]));
const SEQUENCE_ANSWERS = TABLES.flatMap(([, answers]) => read(answers).sequences);
const STATE = Object.freeze({ idle: [], recording: ['recording'], paused: ['paused'], transcribing: ['transcribing'] });

function shape(result) {
  const isObject = value => value !== null && typeof value === 'object' && !Array.isArray(value);
  const answer = { ok: true, fields: isObject(result) ? Object.keys(result).sort() : null };
  const items = Object.fromEntries(Object.entries(isObject(result) ? result : {})
    .filter(([, value]) => Array.isArray(value) && isObject(value[0])).map(([key, value]) => [key, Object.keys(value[0]).sort()]));
  if (Object.keys(items).length) answer.items = items;
  return answer;
}

async function fakeAnswer({ method, params, state }) {
  const timers = [];
  const core = createFakeCore({ state: STATE[state], schedule: fn => timers.push(fn) });
  const kinds = [];
  core.on('job_progress', job => { if (!kinds.includes(job.kind)) kinds.push(job.kind); });
  let result;
  try {
    result = await core.call(method, params);
  } catch {
    return { ok: false };
  }
  while (timers.length) timers.shift()();
  return { ...shape(result), ...(kinds.length ? { jobs: kinds } : {}) };
}

const NAMED = { settings: CORE.settings_fields, recording: KEPT.recording_fields };
const kept = ({ name, error, ...rest }) => (typeof rest.fields === 'string' ? { ...rest, fields: NAMED[rest.fields] } : rest);

test('the table and the core\'s answers hold the same cases, and both start from the fake\'s settings', () => {
  assert.deepEqual(CORE.calls.map(answer => answer.name), CASES.calls.map(one => one.name));
  assert.equal(new Set(CASES.calls.map(one => one.name)).size, CASES.calls.length, 'case names are unique');
  assert.deepEqual(CORE.places.map(({ stamp, day_parts }) => ({ stamp, day_parts })), CASES.places);
  assert.deepEqual(CORE.transitions.map(answer => answer.name), CASES.transitions.map(one => one.name));
  assert.deepEqual(SETTINGS, CASES.settings);
  assert.ok(CASES.calls.some(one => CORE.calls.find(answer => answer.name === one.name).ok) && CORE.calls.some(answer => !answer.ok));
});

test('the fake core accepts and refuses what the core does, with the same reply fields and job kinds', async () => {
  const differ = [];
  for (const [at, one] of CASES.calls.entries()) {
    const fake = await fakeAnswer(one);
    const core = kept(CORE.calls[at]);
    try { assert.deepEqual(fake, core); } catch { differ.push(`${one.name}: fake ${JSON.stringify(fake)}, core ${JSON.stringify(core)}`); }
  }
  assert.deepEqual(differ, []);
});

test('the fake core\'s settings.get lists the fields the core\'s does', async () => {
  assert.deepEqual(Object.keys(await createFakeCore().call('settings.get')).sort(), CORE.settings_fields);
});

// The storage guard's tier, health and staleness among them (plan T0-2, rows W1 to W8): their
// names here, their types in conformance-types.test.mjs.
test('the fake core\'s status lists the device fields the core\'s does', async () => {
  assert.deepEqual(Object.keys((await createFakeCore().call('status')).device).sort(), CORE.status_device_fields);
});

test('the fake core places a recording in the day and part the core does (LIB-5)', () => {
  const differ = CORE.places.filter(({ stamp, day_parts, ...core }) => JSON.stringify(place(stamp, day_parts)) !== JSON.stringify(core))
    .map(({ stamp, day_parts, ...core }) => `${stamp} ${day_parts}: fake ${JSON.stringify(place(stamp, day_parts))}, core ${JSON.stringify(core)}`);
  assert.deepEqual(differ, []);
});

// What the front end reads of the fake's state, as core_answers.py `seen` reads the core's.
async function fakeSeen(core, run) {
  const { state, session, queue } = await core.call('status');
  let accepted = true;
  try {
    await core.call('settings.set', { values: { source: 'omi' } });
    await core.call('settings.set', { values: { source: 'mic' } });
  } catch {
    accepted = false;
  }
  run();
  return { state, session: session && { status: session.status, live_state: session.live_state },
    transcribing: queue.filter(row => row.status === 'transcribing').map(row => Object.keys(row).sort()), busy_setting_accepted: accepted };
}

test('the fake core\'s capture states move as the core\'s do: Stop keeps the session open, Finish closes it, a part transcribing is in the queue', async () => {
  const differ = [];
  for (const [at, one] of CASES.transitions.entries()) {
    const timers = [];
    const run = () => { while (timers.length) timers.shift()(); };
    const core = createFakeCore({ state: STATE[one.from], schedule: fn => timers.push(fn) });
    const seen = [await fakeSeen(core, run)];
    for (const kind of one.steps) {
      await core.call('command', { kind });
      run();
      seen.push(await fakeSeen(core, run));
    }
    try { assert.deepEqual(seen, CORE.transitions[at].seen); } catch { differ.push(`${one.name}: fake ${JSON.stringify(seen)}, core ${JSON.stringify(CORE.transitions[at].seen)}`); }
  }
  assert.deepEqual(differ, []);
});

test('the kept core answers are what the core says now', t => {
  const python = process.env.ESCUCHITO_CORE_PYTHON || null;
  if (!python) { t.skip('no core Python: set ESCUCHITO_CORE_PYTHON to run the core\'s half'); return; }
  const coreFolder = path.join(HERE, '..', '..', '..', 'core');
  const run = spawnSync(python, ['-B', path.join(FOLDER, 'core_answers.py')], {
    cwd: coreFolder, encoding: 'utf8', env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' }, timeout: 120_000,
  });
  assert.equal(run.status, 0, run.stderr);
  const files = ['core-answers.json', ...TABLES.map(([, answers]) => answers), 'tree-answers.json'].map(name => fs.readFileSync(path.join(FOLDER, name), 'utf8'));
  assert.equal(run.stdout, files.join(''),
    'a kept answer file is stale: from core/, run python -B ../shell/ui/testing/conformance/core_answers.py --write');
});

// A reply value a sequence step keeps: `key`, or the list of values a path through lists
// finds: `key[]` is each item of a list, `*[]` each item of every list an object holds
// (`key[].field`, `days[].parts.*[].id`; core_answers.py `found` and `pick`).
const isObject = value => value !== null && typeof value === 'object' && !Array.isArray(value);
function found(value, [head, ...rest]) {
  if (head === undefined) return [value];
  if (head === '*[]') return (isObject(value) ? Object.values(value).filter(Array.isArray).flat() : []).flatMap(item => found(item, rest));
  const listed = head.endsWith('[]');
  const next = isObject(value) ? value[listed ? head.slice(0, -2) : head] ?? null : null;
  if (!listed) return found(next, rest);
  return Array.isArray(next) ? next.flatMap(item => found(item, rest)) : [next];
}
const pick = (result, keyPath) => { const values = found(result, keyPath.split('.')); return keyPath.includes('[]') ? values : values[0]; };
// The replies whose whole key tree a step keeps, and the tree, as core_answers.py `tree`,
// `items` and `merge` make it: each value's JSON type, an object's keys with theirs, a list's
// items merged into one tree per kind of item (a row's `type`, a part's `kind`, as "=line").
const TREED = ['library.recording', 'library.days', 'library.search'];
const kindOf = item => (isObject(item) ? ['type', 'kind'].map(key => item[key]).find(v => typeof v === 'string' && v.startsWith('=')) ?? '' : '');
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
function tree(value) {
  if (value === null) return 'null';
  if (Array.isArray(value)) {
    return items(value.map(item => (isObject(item) ? { ...tree(item), ...Object.fromEntries(['type', 'kind'].filter(key => typeof item[key] === 'string').slice(0, 1).map(key => [key, `=${item[key]}`])) } : tree(item))));
  }
  if (isObject(value)) return Object.fromEntries(Object.keys(value).sort().map(key => [key, tree(value[key])]));
  return typeof value;
}
function items(trees) {
  const out = new Map();
  for (const one of trees) out.set(kindOf(one), out.has(kindOf(one)) ? merge(out.get(kindOf(one)), one) : one);
  return [...out.keys()].sort().map(kind => out.get(kind));
}
function merge(a, b) {
  if (same(a, b) || b === 'null' || same(b, [])) return a;
  if (a === 'null' || same(a, [])) return b;
  if (isObject(a) && isObject(b)) return Object.fromEntries([...new Set([...Object.keys(a), ...Object.keys(b)])].sort().map(key => [key, key in a && key in b ? merge(a[key], b[key]) : a[key] ?? b[key]]));
  if (Array.isArray(a) && Array.isArray(b)) return items([...a, ...b]);
  return [...new Set([...String(a).split('|'), ...String(b).split('|')])].sort().join('|');
}
// Where the fake's tree and the core's kept one disagree, every key and type at every depth. A
// null or an empty list in the core's tree says nothing of the type (the core's scratch store
// holds less than the synthetic data), so the fake's may be anything there; a null or an empty
// list in the fake's, where the core's holds a value, is a misfit. When both lists hold items,
// an item kind one side alone has is a misfit.
function misfits(fake, core, at = '') {
  if (core === 'null' || same(core, [])) return [];
  if (Array.isArray(fake) && Array.isArray(core) && fake.length) {
    const has = (list, item) => list.some(other => kindOf(other) === kindOf(item));
    return [...fake.flatMap(item => (has(core, item) ? misfits(item, core.find(other => kindOf(other) === kindOf(item)), `${at}[${kindOf(item)}]`)
      : [`${at}[${kindOf(item)}] only in the fake`])),
    ...core.filter(item => !has(fake, item)).map(item => `${at}[${kindOf(item)}] only in the core`)];
  }
  if (isObject(fake) && isObject(core)) {
    return [...new Set([...Object.keys(fake), ...Object.keys(core)])].sort().flatMap(key => (!(key in core) ? [`${at}.${key} only in the fake`]
      : !(key in fake) ? [`${at}.${key} only in the core`] : misfits(fake[key], core[key], `${at}.${key}`)));
  }
  return same(fake, core) ? [] : [`${at || '.'} is ${JSON.stringify(fake)} in the fake, ${JSON.stringify(core)} in the core`];
}

const resolve = (params, results) => (params !== null && typeof params === 'object' && !Array.isArray(params)
  ? (Object.keys(params).join() === '$from' ? pick(results[params.$from[0]], params.$from[1])
    : Object.fromEntries(Object.entries(params).map(([key, value]) => [key, resolve(value, results)])))
  : params);

test('the core\'s scratch store for the sequences holds the fake\'s people and recordings', () => {
  const { data } = createFakeCore();
  assert.deepEqual(MORE.store.people, data.people.map(p => [p.id, p.name, p.voiceprints]));
  for (const want of MORE.store.recordings) {
    const r = data.recordings.find(one => one.id === want.id);
    const speakers = r.speakers.map(({ id, label, person_id, dismissed, suggestion, merged_into, talk_s }) => ({ id, label, person_id, dismissed, suggestion, merged_into, talk_s }));
    // A recording a move uses lists its turns: each of the fake's lines, as speaker, start, end.
    const turns = want.turns && { turns: r.lines.map(line => [line.speaker_id, line.start_s, line.end_s]) };
    // One the reader, the list and the search read speech from lists its parts and lines; a
    // part with a non-speech row's source also lists it (core_store.py `parts`).
    const part = s => Object.fromEntries(['markers', 'source', 'wall_s', 'incomplete_reason', 'withheld_reason'].filter(key => key in s).map(key => [key, s[key]]));
    const lines = want.lines && { segments: r.segments.map(s => [s.id, s.status, s.start_s, s.duration_s, ...(Object.keys(part(s)).length ? [part(s)] : [])]),
      lines: r.lines.map(line => [line.segment_id, line.start_s, line.end_s, line.text]) };
    assert.deepEqual({ id: r.id, deleted: r.deleted, started_at: r.started_at, kind: r.kind, created_at: r.created_at, summary: r.summary?.status ?? null, speakers, ...turns, ...lines }, want);
  }
});

test('the fake core answers each sequence of calls as the core does, step by step', async () => {
  assert.deepEqual(SEQUENCE_ANSWERS.map(one => one.name), SEQUENCES.map(one => one.name));
  const differ = [];
  for (const [at, one] of SEQUENCES.entries()) {
    // Every job's work is held until a `job` step runs it; only the pushes it sends then land.
    const held = new Map();
    const later = [];
    const core = createFakeCore({ settings: one.settings ?? {}, schedule: (fn, ms, job) => (job ? held.set(job, fn) : later.push(fn)) });
    const ended = new Map();
    core.on('job_progress', job => ended.set(job.job_id, job.state));
    const results = [];
    const steps = [];
    for (const step of one.steps) {
      if ('job' in step) {
        const id = resolve(step.job, results);
        const mark = later.length;
        held.get(id)?.();
        held.delete(id);
        for (const fn of later.splice(mark)) fn();
        steps.push({ ok: true, ended: ended.get(id) ?? null });
        results.push(null);
        continue;
      }
      try {
        const result = await core.call(step.method, resolve(step.params, results));
        results.push(result);
        const values = Object.fromEntries((step.keep ?? []).map(keyPath => [keyPath, pick(result, keyPath) ?? null]));
        const wanted = TREED.includes(step.method) ? SEQUENCE_ANSWERS[at].steps[steps.length]?.tree : undefined;
        const misfit = wanted === undefined ? [] : misfits(tree(result), TREES.get(wanted));
        steps.push({ ok: true, fields: shape(result).fields, ...(step.keep ? { values } : {}),
          ...(TREED.includes(step.method) ? { tree: misfit.length ? { [wanted]: misfit } : wanted } : {}) });
      } catch {
        results.push(null);
        steps.push({ ok: false });
      }
    }
    const want = SEQUENCE_ANSWERS[at].steps.map(kept);
    try { assert.deepEqual(steps, want); } catch { differ.push(`${one.name}: fake ${JSON.stringify(steps)}, core ${JSON.stringify(want)}`); }
  }
  assert.deepEqual(differ, []);
});

// The comparison itself, on small trees as `tree` makes them.
const KEPT_TREE = { audio: { files: [], player: 'boolean', state: 'string' }, rows: [{ at_s: 'number', type: '=failed' }, { text: 'string', type: '=line' }], title: 'null' };

test('the tree comparison reports a fake null or empty list where the core kept a value, and an item kind one side alone has', () => {
  const renamed = [{ at_s: 'number', type: '=failed' }, { text: 'string', type: '=utterance' }];
  // A null or an empty list in the core's tree says nothing: the scratch store holds less.
  const fuller = { ...KEPT_TREE, audio: { ...KEPT_TREE.audio, files: [{ format: 'string', path: 'string' }] }, title: 'string' };
  assert.deepEqual({
    'audio null': misfits({ ...KEPT_TREE, audio: 'null' }, KEPT_TREE),
    'rows empty': misfits({ ...KEPT_TREE, rows: [] }, KEPT_TREE),
    'a row type renamed': misfits({ ...KEPT_TREE, rows: renamed }, KEPT_TREE),
    'the core null or empty': misfits(fuller, KEPT_TREE),
  }, {
    'audio null': ['.audio is "null" in the fake, {"files":[],"player":"boolean","state":"string"} in the core'],
    'rows empty': ['.rows is [] in the fake, [{"at_s":"number","type":"=failed"},{"text":"string","type":"=line"}] in the core'],
    'a row type renamed': ['.rows[=utterance] only in the fake', '.rows[=line] only in the core'],
    'the core null or empty': [],
  });
});

test('the tree comparison reports a key one side alone has and a changed type, at any depth, and nothing for the same tree', () => {
  const rows = [{ at_s: 'number', type: '=failed' }, { text: 'number', type: '=line' }];
  assert.deepEqual({
    same: misfits(structuredClone(KEPT_TREE), KEPT_TREE),
    'a key added': misfits({ ...KEPT_TREE, audio: { ...KEPT_TREE.audio, path: 'string' } }, KEPT_TREE),
    'a key missing': misfits({ audio: KEPT_TREE.audio, rows: KEPT_TREE.rows }, KEPT_TREE),
    'a type changed': misfits({ ...KEPT_TREE, rows }, KEPT_TREE),
    'a list for an object': misfits({ ...KEPT_TREE, audio: ['string'] }, KEPT_TREE),
  }, {
    same: [],
    'a key added': ['.audio.path only in the fake'],
    'a key missing': ['.title only in the core'],
    'a type changed': ['.rows[=line].text is "number" in the fake, "string" in the core'],
    'a list for an object': ['.audio is ["string"] in the fake, {"files":[],"player":"boolean","state":"string"} in the core'],
  });
});
