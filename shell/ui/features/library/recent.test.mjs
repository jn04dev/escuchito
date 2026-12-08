// Recent (UI-2, LIB-3, LIB-6, LIB-7, UI-17): the library feature mounted by the shell in the
// fake window, over the fake core and its synthetic library (testing/synthetic-data.mjs, where
// today is Friday 20 November 2026).
import test from 'node:test';
import assert from 'node:assert/strict';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { createFakeCore } from '../../testing/fake-core.js';
import { FakeEvent } from '../../testing/fake-dom.js';
import * as library from './library.js';

const start = (options = {}) => startInFakeWindow({ ...options, overrides: { library } });
const recent = doc => doc.querySelector('[data-slot="recent"]');
const ids = nodes => [...nodes].map(node => Number(node.dataset.id));

test('Recent lists each day the core gives, newest first, as its own block with a heading, totals and the parts that hold recordings (UI-2)', async () => {
  const { doc, core } = await start();
  const answer = await core.call('library.days', {});
  const blocks = [...recent(doc).querySelectorAll('.day')];
  assert.deepEqual(blocks.map(block => block.dataset.day), answer.days.map(day => day.day));
  const [today, yesterday] = blocks;
  assert.equal(today.querySelector('.day-heading').textContent, 'Today');
  assert.equal(today.querySelector('.day-totals').textContent, '3 recordings · 59 min');
  assert.equal(yesterday.querySelector('.day-heading').textContent, 'Yesterday');
  assert.equal(yesterday.querySelector('.day-totals').textContent, '1 recording · 27 min');
  assert.equal(blocks[2].querySelector('.day-heading').textContent, 'Monday 16 November');
  assert.deepEqual([...today.querySelectorAll('.day-part')].map(part => part.dataset.part), ['morning', 'afternoon'], 'empty parts are not shown');
  assert.deepEqual([...today.querySelectorAll('.day-part-name')].map(name => name.textContent), ['Morning', 'Afternoon']);
  assert.deepEqual(ids(today.querySelectorAll('.day-part[data-part="morning"] .recording')), [101, 102]);
  assert.deepEqual(ids(today.querySelectorAll('.day-part[data-part="afternoon"] .recording')), [103]);
});

const row = (doc, id) => recent(doc).querySelector(`.recording[data-id="${id}"]`);
const meta = node => [...node.querySelectorAll('.recording-meta .meta')].map(piece => piece.textContent);

test('a row shows its time, title, length, source and speakers (names, else a count), and where its time came from (LIB-3, LIB-7)', async () => {
  const { doc } = await start();
  const first = row(doc, 101);
  assert.deepEqual(['time', 'title', 'duration'].map(name => first.querySelector(`.recording-${name}`).textContent), ['07:45', 'Planning the lentil recipe', '10 min']);
  assert.deepEqual(meta(first), ['Pendant', 'Ana Prueba, Leo Ejemplo and 1 more', 'Mac’s clock']);
  assert.deepEqual(meta(row(doc, 102)), ['Microphone', '4 speakers', 'Mac’s clock']);
  assert.deepEqual(meta(row(doc, 104)), ['Microphone', 'Teo Ensayo and 1 more', 'Mac’s clock']);
});

test('a pendant recording says its time is the pendant\'s clock, which can be wrong, and when it was imported; an import shows its imported time only (LIB-7, SAT-33)', async () => {
  const { doc } = await start();
  const pendant = row(doc, 108);
  assert.deepEqual(meta(pendant), ['Pendant', 'Pendant’s clock', 'Imported 11:05']);
  assert.equal(pendant.querySelector('.meta-pendant-clock').getAttribute('title'), 'This time comes from the pendant’s clock, which can be wrong.');
  assert.deepEqual(meta(row(doc, 107)), ['File', 'Imported 19:05']);
});

test('a recording made at 01:30 on Wednesday is listed under Tuesday, Night, showing 01:30 and its own date (SAT-15, LIB-5)', async () => {
  const { doc } = await start();
  const night = row(doc, 115);
  assert.equal(night.closest('.day').dataset.day, '2026-11-10');
  assert.equal(night.closest('.day-part').dataset.part, 'night');
  assert.equal(night.querySelector('.recording-time').textContent, '01:30');
  assert.deepEqual(meta(night), ['Pendant', 'Wed 11 Nov', 'Mac’s clock']);
});

const strip = block => ({
  parts: [...block.querySelectorAll('.day-strip .strip-part')].map(part => [part.dataset.part, part.style.left, part.style.width]),
  marks: [...block.querySelectorAll('.day-strip .strip-mark')].map(mark => [Number(mark.dataset.id), mark.style.left, mark.style.width]),
});

test('each day\'s strip runs from Morning\'s start to the next Morning\'s, the four parts tinted, and is filled where its recordings fall (UI-2)', async () => {
  const { doc } = await start();
  const today = recent(doc).querySelector('.day[data-day="2026-11-20"]');
  assert.deepEqual(strip(today), {
    parts: [['morning', '0%', '33.333%'], ['afternoon', '33.333%', '20.833%'], ['evening', '54.167%', '20.833%'], ['night', '75%', '25%']],
    // 07:45 for 582 s, 10:30 for 1,360 s, 12:40 for 1,621 s, from 04:00
    marks: [[101, '15.625%', '0.674%'], [102, '27.083%', '1.574%'], [103, '36.111%', '1.876%']],
  });
  assert.equal(today.querySelector('.day-strip').getAttribute('aria-hidden'), 'true', 'the list below says the same in words');
});

test('the strip follows the day parts in settings: with Morning at 06:00 it starts at 06:00', async () => {
  const { doc } = await start({ core: { settings: { day_parts: ['06:00', '12:00', '17:00', '22:00'] } } });
  const today = recent(doc).querySelector('.day[data-day="2026-11-20"]');
  assert.deepEqual(strip(today).parts.map(([part, , width]) => [part, width]), [['morning', '25%'], ['afternoon', '20.833%'], ['evening', '20.833%'], ['night', '33.333%']]);
  assert.deepEqual(strip(today).marks[0], [101, '7.292%', '0.674%']);
});

const placeOf = (doc, id) => { const node = row(doc, id); return node && `${node.closest('.day').dataset.day} ${node.closest('.day-part').dataset.part} ${node.querySelector('.recording-time').textContent}`; };

test('changing Morning to 06:00 regroups the list without a restart: a recording at 05:10 moves to the day before, under Night (SAT-15)', async () => {
  const core = createFakeCore({ schedule: fn => setImmediate(fn) });
  core.data.recordings.find(r => r.id === 101).started_at = '2026-11-20T05:10:00';
  const { doc, settle } = await start({ fakeCore: core });
  assert.equal(placeOf(doc, 101), '2026-11-20 morning 05:10');
  await core.call('settings.set', { values: { day_parts: ['06:00', '12:00', '17:00', '22:00'] } });
  await settle();
  assert.equal(placeOf(doc, 101), '2026-11-19 night 05:10');
});

test('the list is read as the core wrote it: the Mac\'s time zone moves no recording and no heading (SAT-15)', async () => {
  const drawn = async zone => {
    process.env.TZ = zone;
    const { doc } = await start();
    return [...recent(doc).querySelectorAll('.day')].map(day => `${day.querySelector('.day-heading').textContent}: ${[...day.querySelectorAll('.recording')].map(node => `${node.querySelector('.recording-time').textContent} ${meta(node).join(' ')}`).join(', ')}`);
  };
  const before = process.env.TZ;
  try {
    const east = await drawn('Pacific/Kiritimati');
    assert.deepEqual(await drawn('Pacific/Pago_Pago'), east);
    assert.equal(east[0].slice(0, 6), 'Today:');
  } finally {
    if (before === undefined) delete process.env.TZ; else process.env.TZ = before;
  }
});

test('a change in the library reaches the list: a recording moved to Deleted leaves Recent (library_changed)', async () => {
  const { doc, core, settle } = await start();
  const listed = () => ids(recent(doc).querySelectorAll('.recording'));
  assert.deepEqual(listed().slice(0, 3), [101, 102, 103]);
  await core.call('transcripts.batch', { ids: [102], action: 'delete' });
  await settle();
  assert.deepEqual(listed().slice(0, 3), [101, 103, 104]);
});

const listedIds = doc => ids(recent(doc).querySelectorAll('.recording'));
const noSpeechSwitch = doc => recent(doc).querySelector('input[data-action="show-no-speech"]');

test('a recording with no speech is hidden until "Show recordings with no speech" is on, and is then marked (LIB-6)', async () => {
  const { doc, settle } = await start();
  const toggle = noSpeechSwitch(doc);
  assert.equal(toggle.getAttribute('role'), 'switch');
  assert.equal(toggle.closest('label').textContent, 'Show recordings with no speech');
  assert.equal(toggle.checked, false);
  assert.equal(listedIds(doc).includes(105), false);
  toggle.checked = true;
  toggle.dispatchEvent(new FakeEvent('change', { bubbles: true }));
  await settle();
  assert.equal(listedIds(doc).includes(105), true);
  assert.deepEqual(meta(row(doc, 105)), ['Pendant', 'Mac’s clock', 'No speech']);
  toggle.checked = false;
  toggle.dispatchEvent(new FakeEvent('change', { bubbles: true }));
  await settle();
  assert.equal(listedIds(doc).includes(105), false);
});

test('nothing the core lists is hidden: a recording with no lines that the core counts as speech (a quarantined part, say) is listed with the switch off (SAT-33)', async () => {
  const core = createFakeCore({ schedule: fn => setImmediate(fn) });
  const quarantined = core.data.recordings.find(r => r.id === 109);
  quarantined.lines = [];
  quarantined.no_speech = false;
  const { doc } = await start({ fakeCore: core });
  assert.equal(listedIds(doc).includes(109), true);
});

test('an empty library says so plainly (UI-17)', async () => {
  const { doc } = await start({ core: { empty: true } });
  assert.equal(recent(doc).querySelectorAll('.day').length, 0);
  assert.deepEqual([...recent(doc).querySelectorAll('.recent-empty > *')].map(node => node.textContent),
    ['No recordings yet.', 'Recordings from the pendant, the microphone or an imported file appear here once they are transcribed.']);
});

test('work in progress shows above the days: a part being transcribed, with its source and length (UI-17)', async () => {
  const { doc } = await start({ core: { state: ['transcribing'] } });
  assert.deepEqual([...recent(doc).querySelectorAll('.work .work-item')].map(node => node.textContent), ['Transcribing · Microphone · 20 min']);
  assert.equal(recent(doc).querySelector('.work-title').textContent, 'In progress');
});

test('a recording with a part that could not be transcribed says so with the core\'s reason, and Retry sends that part to library.retry_part (W15)', async () => {
  const { doc, core, settle } = await start();
  const failed = row(doc, 104);
  assert.equal(failed.querySelector('.recording-problem .problem-text').textContent, 'A part couldn’t be transcribed: The audio could not be decoded');
  const retry = failed.querySelector('button[data-action="retry-part"]');
  assert.equal(retry.textContent, 'Retry');
  retry.click();
  await settle();
  assert.equal(core.data.recordings.find(r => r.id === 104).segments.find(s => s.id === 1042).status, 'captured', 'the core took the retry of part 1042');
  assert.equal(doc.querySelector('.toast').textContent, 'The part will be transcribed again.');
});

test('a recording the index cannot read is listed with that mark, never hidden (L10 row 27)', async () => {
  const unreadable = answer => { for (const day of answer.days ?? []) for (const item of Object.values(day.parts).flat()) if (item.id === 109) Object.assign(item, { unreadable: true }); return answer; };
  const wrap = core => ({ ...core, call: async (method, params) => { const answer = await core.call(method, params); return method === 'library.days' ? unreadable(answer) : answer; } });
  const { doc } = await start({ wrap });
  const marked = row(doc, 109).querySelector('.meta-unreadable');
  assert.equal(marked.textContent, 'Can’t be read');
  assert.equal(marked.getAttribute('title'), 'Escuchito couldn’t read this recording’s lines. It is listed so that nothing is hidden.');
});

test('Recent shows fourteen days at a time; "Show earlier days" adds the next ones, and a refresh keeps every day loaded (long lists in windows)', async () => {
  const { doc, core, settle } = await start();
  const days = () => [...recent(doc).querySelectorAll('.day')].map(day => day.dataset.day);
  const more = () => recent(doc).querySelector('button[data-action="more-days"]');
  assert.equal(days().length, 14);
  assert.equal(days().at(-1), '2026-11-03');
  assert.equal(more().textContent, 'Show earlier days');
  more().click();
  await settle();
  assert.equal(days().length, 18);
  assert.equal(days().at(-1), '2026-10-29');
  assert.equal(more() === null, true, 'nothing older to show');
  await core.call('transcripts.batch', { ids: [136], action: 'delete' });
  await settle();
  assert.equal(days().length, 18, 'the refresh reads every day that was loaded');
  assert.deepEqual(listedIds(doc).slice(-1), [137]);
});

test('a recording the core calls partial, with no failed part waiting in the queue, is marked Incomplete (UI-17)', async () => {
  const partial = answer => { for (const day of answer.days ?? []) for (const item of Object.values(day.parts).flat()) if (item.id === 109) Object.assign(item, { partial: true }); return answer; };
  const wrap = core => ({ ...core, call: async (method, params) => { const answer = await core.call(method, params); return method === 'library.days' ? partial(answer) : answer; } });
  const { doc } = await start({ wrap });
  const mark = row(doc, 109).querySelector('.meta-partial');
  assert.equal(mark.textContent, 'Incomplete');
  assert.equal(mark.getAttribute('title'), 'A part of this recording failed or stopped early. The reader shows where.');
  assert.equal(row(doc, 104).querySelectorAll('.meta-partial').length, 0, 'a failed part in the queue says more, with its Retry');
});

// "In progress" (UI-17) is the work being done: a failed part shows there only for the recording
// still open, which has no row yet; any other failed part is on its recording's row (W15).
const workItems = doc => [...recent(doc).querySelectorAll('.work .work-item')];

test('a failed part of a recording moved to Deleted is not shown in progress, and offers no Retry (UI-17)', async () => {
  const { doc, core, settle } = await start();
  await core.call('transcripts.batch', { ids: [104], action: 'delete' });
  await settle();
  assert.equal(workItems(doc).length, 0);
  assert.equal(recent(doc).querySelector('button[data-action="retry-part"][data-segment="1042"]'), null);
});

test('a failed part of a recording older than the days shown, or hidden by the switch, is not shown in progress (UI-17)', async () => {
  const core = createFakeCore({ schedule: fn => setImmediate(fn) });
  for (const id of [136, 105]) core.data.recordings.find(r => r.id === id).segments[0].status = 'failed';
  const { doc } = await start({ fakeCore: core });
  assert.equal(listedIds(doc).some(id => id === 136 || id === 105), false, 'neither is listed');
  assert.equal(workItems(doc).length, 0);
});

test('a failed part of the recording still open, which has no row yet, is shown in progress with its Retry (UI-17, W15)', async () => {
  const part = { id: 9003, session_id: 900, status: 'failed', source: 'mic', duration_s: 300, error: 'The audio could not be decoded' };
  const add = status => ({ ...status, queue: [...status.queue, part] });
  const wrap = core => ({ ...core, on: (name, fn) => core.on(name, name === 'status' ? status => fn(add(status)) : fn),
    call: async (method, params) => { const answer = await core.call(method, params); return method === 'status' ? add(answer) : answer; } });
  const { doc, core, settle } = await start({ core: { state: ['recording'] }, wrap });
  assert.deepEqual(workItems(doc).map(item => item.childNodes[0].textContent), ['Couldn’t be transcribed · Microphone · 5 min']);
  assert.equal(workItems(doc)[0].querySelector('.problem-text').textContent, 'The audio could not be decoded');
  assert.equal(workItems(doc)[0].querySelector('button[data-action="retry-part"]').dataset.segment, '9003');
  await core.call('command', { kind: 'end_session' });
  await settle();
  assert.equal(workItems(doc).length, 0, 'once the recording is no longer open, its failed part leaves In progress');
});

test('a captured part waiting to transcribe shows in progress when unlisted and on its row when listed (UI-17)', async () => {
  const queued = [
    { id: 9004, session_id: 900, status: 'captured', source: 'omi', duration_s: 300 },
    { id: 9005, session_id: 101, status: 'captured', source: 'omi', duration_s: 120 },
  ];
  const add = status => ({ ...status, queue: [...status.queue, ...queued] });
  const wrap = core => ({ ...core, on: (name, fn) => core.on(name, name === 'status' ? status => fn(add(status)) : fn),
    call: async (method, params) => { const answer = await core.call(method, params); return method === 'status' ? add(answer) : answer; } });
  const { doc } = await start({ wrap });
  assert.deepEqual(workItems(doc).map(item => item.textContent), ['Waiting to be transcribed · Pendant · 5 min']);
  assert.equal(row(doc, 101).querySelector('.recording-progress').textContent, 'Waiting to be transcribed');
});
