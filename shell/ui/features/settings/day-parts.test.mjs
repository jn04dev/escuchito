// Day parts (LIB-5, SAT-15's Settings step): four start times, the ranges they make, Reset,
// and a start out of clock order refused before it reaches the core.
import test from 'node:test';
import assert from 'node:assert/strict';
import * as settings from './settings.js';
import { checkDayParts, DEFAULT_DAY_PARTS } from './day-parts.js';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { FakeEvent, keydown } from '../../testing/fake-dom.js';
import { refuse } from '../../testing/fake-library.js';

const words = node => node?.textContent.replace(/\s+/g, ' ').trim() ?? null;
const open = (options = {}) => startInFakeWindow({ hash: '#/settings/day-parts', overrides: { settings }, ...options });
const fields = doc => [0, 1, 2, 3].map(at => doc.querySelector(`#settings-day-part-${at}`));
const status = doc => doc.querySelector('[data-setting="day_parts"] .setting-status');
function type(field, value) {
  field.focus();
  field.value = value;
  field.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  field.dispatchEvent(new FakeEvent('change', { bubbles: true }));
}

test('the rule: four HH:MM starts in clock order counted from Morning, so Night may start after midnight', () => {
  assert.deepEqual(DEFAULT_DAY_PARTS, ['04:00', '12:00', '17:00', '22:00']);
  assert.equal(checkDayParts(['04:00', '12:00', '17:00', '22:00']), null);
  assert.equal(checkDayParts(['06:00', '12:00', '17:00', '01:00']), null);
  assert.equal(checkDayParts(['22:00', '23:00', '02:00', '03:00']), null);
  assert.equal(checkDayParts(['04:00', '03:00', '17:00', '22:00']), 'order');
  assert.equal(checkDayParts(['04:00', '12:00', '12:00', '22:00']), 'order');
  assert.equal(checkDayParts(['04:00', '17:00', '12:00', '22:00']), 'order');
  assert.equal(checkDayParts(['04:00', '12:00', '17:00', '04:00']), 'order');
  assert.equal(checkDayParts(['24:00', '12:00', '17:00', '22:00']), 'format');
  assert.equal(checkDayParts(['4:00', '12:00', '17:00', '22:00']), 'format');
  assert.equal(checkDayParts(['04:00', '12:00', '17:00']), 'format');
});

test('Day parts shows the four starts the core holds, the range each covers, and what a day is', async () => {
  const { doc } = await open({ core: { settings: { day_parts: ['05:00', '12:00', '18:00', '23:00'] } } });
  assert.deepEqual(fields(doc).map(field => field.value), ['05:00', '12:00', '18:00', '23:00']);
  assert.deepEqual([...doc.querySelectorAll('.day-part')].map(row => [words(row.querySelector('label')), words(row.querySelector('.day-part-range'))]),
    [['Morning', 'until 12:00'], ['Afternoon', 'until 18:00'], ['Evening', 'until 23:00'], ['Night', 'until 05:00 the next morning']]);
  assert.match(words(doc.querySelector('[data-setting="day_parts"] .setting-help')), /from Morning at 05:00 until Morning at 05:00 the next day/);
  assert.match(words(doc.querySelector('[data-setting="day_parts"] .setting-help')), /before 05:00 belongs to the day before, under Night/);
  const previewBands = [...doc.querySelectorAll('.day-parts-preview .strip-part')];
  assert.equal(previewBands.length, 4);
  assert.deepEqual([...doc.querySelectorAll('.day-parts-ticks span')].map(n => n.textContent), ['05:00', '12:00', '18:00', '23:00', '05:00']);
});

test('a start in order saves at once; the ranges follow the core\'s answer', async () => {
  const { doc, core, settle } = await open();
  type(fields(doc)[0], '06:00');
  await settle();
  assert.deepEqual(core.settings().day_parts, ['06:00', '12:00', '17:00', '22:00']);
  assert.equal(words(status(doc)), 'Saved');
  assert.equal(words(doc.querySelectorAll('.day-part-range')[3]), 'until 06:00 the next morning');
});

test('a start written as H:MM is saved as HH:MM; Night may start after midnight', async () => {
  const { doc, core, settle } = await open();
  type(fields(doc)[3], '1:30');
  await settle();
  assert.deepEqual(core.settings().day_parts, ['04:00', '12:00', '17:00', '01:30']);
  assert.equal(fields(doc)[3].value, '01:30');
});

test('a start out of clock order is refused here: not sent, kept in its field, and the line says why', async () => {
  const { doc, core, settle } = await open();
  type(fields(doc)[1], '03:00');
  await settle();
  assert.deepEqual(core.settings().day_parts, ['04:00', '12:00', '17:00', '22:00']);
  assert.equal(status(doc).dataset.state, 'invalid');
  assert.match(words(status(doc)), /run Morning, Afternoon, Evening, Night/);
  assert.equal(fields(doc)[1].value, '03:00');
  assert.equal(fields(doc)[1].getAttribute('aria-invalid'), 'true');
  // A status from the core does not undo the edit while it waits to be corrected.
  core.force('recording');
  await settle();
  assert.equal(fields(doc)[1].value, '03:00');
  type(fields(doc)[1], '13:00');
  await settle();
  assert.deepEqual(core.settings().day_parts, ['04:00', '13:00', '17:00', '22:00']);
  assert.equal(fields(doc)[1].getAttribute('aria-invalid'), null);
});

test('a start that is not a time is refused here, in the page\'s language', async () => {
  const { doc, core, settle } = await open({ core: { settings: { language: 'es' } } });
  type(fields(doc)[2], '25:00');
  await settle();
  assert.deepEqual(core.settings().day_parts, ['04:00', '12:00', '17:00', '22:00']);
  assert.match(words(status(doc)), /HH:MM/);
  assert.match(words(status(doc)), /Escribe/);
});

test('Reset puts the four default starts back, and is off while they are the defaults', async () => {
  const { doc, core, settle } = await open({ core: { settings: { day_parts: ['06:00', '12:00', '18:00', '23:00'] } } });
  const reset = doc.querySelector('[data-action="day-parts-reset"]');
  assert.equal(reset.disabled, false);
  reset.click();
  await settle();
  assert.deepEqual(core.settings().day_parts, ['04:00', '12:00', '17:00', '22:00']);
  assert.deepEqual(fields(doc).map(field => field.value), ['04:00', '12:00', '17:00', '22:00']);
  assert.equal(reset.disabled, true);
});

// A fake core whose settings.set waits for `release()`.
function heldSettings() {
  const held = [];
  return {
    wrap: inner => ({ ...inner, call: (method, params) => (method === 'settings.set' ? new Promise(done => held.push(() => done(inner.call(method, params)))) : inner.call(method, params)) }),
    release: () => { while (held.length) held.shift()(); },
  };
}
// Typed into, not yet finished: an `input` with no `change`.
function draft(field, value) {
  field.focus();
  field.value = value;
  field.dispatchEvent(new FakeEvent('input', { bubbles: true }));
}

test('a save that ends while another start is being typed leaves the typing alone', async () => {
  const { wrap, release } = heldSettings();
  const { doc, core, settle } = await open({ wrap });
  type(fields(doc)[0], '06:00');
  await settle();
  draft(fields(doc)[1], '13:3');
  release();
  await settle();
  assert.deepEqual(core.settings().day_parts, ['06:00', '12:00', '17:00', '22:00']);
  assert.equal(fields(doc)[0].value, '06:00');
  assert.equal(fields(doc)[1].value, '13:3');
  type(fields(doc)[1], '13:30');
  await settle();
  release();
  await settle();
  assert.deepEqual(core.settings().day_parts, ['06:00', '13:30', '17:00', '22:00']);
  assert.equal(words(status(doc)), 'Saved');
});

test('a save that ends after a start was refused here keeps the refused start and its mark', async () => {
  const { wrap, release } = heldSettings();
  const { doc, core, settle } = await open({ wrap });
  type(fields(doc)[0], '06:00');
  await settle();
  type(fields(doc)[1], '25:00');
  await settle();
  release();
  await settle();
  assert.deepEqual(core.settings().day_parts, ['06:00', '12:00', '17:00', '22:00']);
  assert.equal(fields(doc)[1].value, '25:00');
  assert.equal(fields(doc)[1].getAttribute('aria-invalid'), 'true');
  assert.equal(status(doc).dataset.state, 'invalid');
  assert.match(words(status(doc)), /HH:MM/);
});

test('a save the core refuses while another start is being typed leaves the typing alone, and says Not saved', async () => {
  const { wrap, release } = heldSettings();
  const { doc, core, settle } = await open({ wrap, core: { handlers: { 'settings.set': () => refuse('ValueError', 'settings could not be written') } } });
  type(fields(doc)[0], '06:00');
  await settle();
  draft(fields(doc)[1], '13:3');
  release();
  await settle();
  assert.deepEqual(core.settings().day_parts, ['04:00', '12:00', '17:00', '22:00']);
  assert.equal(fields(doc)[1].value, '13:3');
  assert.equal(words(status(doc)), 'Not saved: settings could not be written');
});

test('a save the core refuses after a start was refused here keeps the refused start\'s mark and reason', async () => {
  const { wrap, release } = heldSettings();
  const { doc, settle } = await open({ wrap, core: { handlers: { 'settings.set': () => refuse('ValueError', 'settings could not be written') } } });
  type(fields(doc)[0], '06:00');
  await settle();
  type(fields(doc)[1], '25:00');
  await settle();
  release();
  await settle();
  assert.equal(fields(doc)[1].value, '25:00');
  assert.equal(fields(doc)[1].getAttribute('aria-invalid'), 'true');
  assert.equal(status(doc).dataset.state, 'invalid');
  assert.match(words(status(doc)), /HH:MM/);
});

test('Esc in a start field is left to the field; Settings stays open', async () => {
  const { doc, app } = await open();
  const field = fields(doc)[0];
  field.focus();
  assert.equal(keydown(field, 'Escape').defaultPrevented, false);
  assert.equal(app.router.current().name, 'settings');
});
