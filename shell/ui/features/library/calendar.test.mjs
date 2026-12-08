// The month calendar in the sidebar (UI-3): the library feature mounted by the shell in the
// fake window over the fake core (today is Friday 20 November 2026).
import test from 'node:test';
import assert from 'node:assert/strict';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { FakeEvent, keydown } from '../../testing/fake-dom.js';
import * as library from './library.js';

const start = (options = {}) => startInFakeWindow({ ...options, overrides: { library } });
const calendar = doc => doc.querySelector('[data-slot="calendar"]');
const cell = (doc, day) => calendar(doc).querySelector(`button[data-day="${day}"]`);
const bar = doc => doc.querySelector('[data-slot="search"] input[data-search-input]');

test('the calendar shows this month from Monday, each day shaded by how much was recorded, and today marked (UI-3)', async () => {
  const { doc } = await start();
  assert.equal(calendar(doc).querySelector('.calendar-month').textContent, 'November 2026');
  assert.deepEqual([...calendar(doc).querySelectorAll('.calendar-weekday')].map(node => node.textContent), ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']);
  const grid = [...calendar(doc).querySelectorAll('.calendar-grid > *')];
  assert.equal(grid.findIndex(node => node.dataset.day === '2026-11-01'), 6, '1 November 2026 is a Sunday');
  // 10 min, 44 min, nothing, 71 min, 90 min
  assert.deepEqual(['2026-11-06', '2026-11-01', '2026-11-02', '2026-11-03', '2026-11-13'].map(day => cell(doc, day).dataset.level), ['1', '2', '0', '3', '3']);
  assert.equal(cell(doc, '2026-11-20').getAttribute('aria-current'), 'date');
  assert.equal(cell(doc, '2026-11-19').getAttribute('aria-current'), null);
  assert.equal(cell(doc, '2026-11-20').disabled, false);
  assert.equal(cell(doc, '2026-11-21').disabled, true);
  assert.equal(cell(doc, '2026-11-21').dataset.future, '');
  assert.equal(cell(doc, '2026-11-20').getAttribute('aria-label'), 'Friday 20 November: 3 recordings, 59 min');
  assert.equal(cell(doc, '2026-11-02').getAttribute('aria-label'), 'Monday 2 November: no recordings');
});

test('a click on a day puts that date into the search bar, and the day is searched (UI-3)', async () => {
  const { doc, env, settle } = await start();
  cell(doc, '2026-11-13').click();
  await settle();
  assert.equal(bar(doc).value, '2026-11-13');
  assert.equal(env.location.hash, '#/search/2026-11-13');
  assert.equal(doc.querySelector('.app').hasAttribute('data-searching'), true);
  assert.deepEqual([...doc.querySelectorAll('[data-slot="recent"] .results .recording')].map(node => Number(node.dataset.id)), [111]);
});

test('a day clicked during a search takes the place of its date and keeps its words', async () => {
  const { doc, settle } = await start();
  const input = bar(doc);
  input.value = 'market';
  input.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  keydown(input, 'Enter');
  await settle();
  cell(doc, '2026-11-13').click();
  await settle();
  assert.equal(bar(doc).value, '2026-11-13 market');
  cell(doc, '2026-11-11').click();
  await settle();
  assert.equal(bar(doc).value, '2026-11-11 market');
});

test('the days that hold the search\'s hits are ringed', async () => {
  const { doc, settle } = await start({ hash: '#/search/Ana%20Prueba' });
  await settle();
  const ringed = [...calendar(doc).querySelectorAll('button[data-hit]')].map(node => node.dataset.day);
  assert.deepEqual(ringed, ['2026-11-13', '2026-11-20']);
  keydown(bar(doc), 'Escape');
  await settle();
  assert.equal(calendar(doc).querySelectorAll('button[data-hit]').length, 0);
});

test('the calendar moves a month back and forward', async () => {
  const { doc, settle } = await start();
  calendar(doc).querySelector('button[data-action="previous-month"]').click();
  await settle();
  assert.equal(calendar(doc).querySelector('.calendar-month').textContent, 'October 2026');
  assert.equal(cell(doc, '2026-10-31').dataset.level, '2', '2,644 s on 31 October');
  assert.equal(cell(doc, '2026-10-31').getAttribute('aria-current'), null);
  calendar(doc).querySelector('button[data-action="next-month"]').click();
  await settle();
  assert.equal(calendar(doc).querySelector('.calendar-month').textContent, 'November 2026');
});

test('the calendar counts a day of no speech only while the switch shows such recordings (LIB-6)', async () => {
  const { doc, settle } = await start();
  assert.equal(cell(doc, '2026-11-18').dataset.level, '0');
  const toggle = doc.querySelector('[data-slot="recent"] input[data-action="show-no-speech"]');
  toggle.checked = true;
  toggle.dispatchEvent(new FakeEvent('change', { bubbles: true }));
  await settle();
  assert.equal(cell(doc, '2026-11-18').dataset.level, '1', '709 s of no speech on 18 November');
});
