// The record control (UI-10): the Escuchito mark starts and stops a recording from the
// current source; while recording the foot shows the timer, the source, Pause, Resume,
// Finish and "add marker". Carried from device-check.test.mjs ("Recording desk navigation,
// pause/resume, duplicate guard and acknowledged Finish ordering").
import test, { mock } from 'node:test';
import assert from 'node:assert/strict';
import { startPendant, text } from '../../testing/pendant-window.js';

const START = Date.parse('2026-11-20T15:40:00-07:00');
const live = (state, source = 'omi') => ({ state, session: { id: 900, status: 'open', source, duration_s: 12, capture_started_at: '2026-11-20T15:39:00-07:00' } });

// A command queue whose results the test decides: `command` answers an id, `command.result`
// and the `command_result` push answer the row the test set for that kind.
function commandsFor(results) {
  const sent = [];
  const rows = new Map();
  return {
    sent,
    answers: {
      command: (params, { push }) => {
        const id = sent.length + 1;
        sent.push(params);
        const row = { id, done_at: '2026-11-20 15:40:01', result: results[params.kind] ?? 'ok' };
        rows.set(id, row);
        setImmediate(() => push('command_result', row));
        return { command_id: id };
      },
      'command.result': params => rows.get(params.id) ?? { id: params.id, done_at: null, result: null },
    },
  };
}

const mark = w => w.find('[data-action="record"]');
const kinds = commands => commands.sent.map(params => params.kind);

test('the mark starts a recording from the current source', async () => {
  const commands = commandsFor({});
  const w = await startPendant({ core: { settings: { source: 'mic' } }, answers: commands.answers });
  assert.equal(mark(w).getAttribute('aria-label'), 'Record');
  assert.match(w.foot(), /Press to record/);
  assert.match(w.foot(), /Built-in mic/);
  await w.press('record');
  assert.deepEqual(commands.sent, [{ kind: 'start_capture', payload: { source: 'mic' } }]);
});

test('before consent the mark records nothing and says why (W16)', async () => {
  const commands = commandsFor({});
  const w = await startPendant({ core: { settings: { consent_accepted: false } }, answers: commands.answers });
  await w.press('record');
  assert.deepEqual(commands.sent, []);
  assert.match(text(w.find('.toast-error')), /Accept consent in setup before recording/);
});

test('the pendant as the source needs a paired pendant first, as the menu-bar panel says', async () => {
  const commands = commandsFor({});
  const w = await startPendant({ core: { settings: { source: 'omi' } }, state: { device: { claimed: false } }, answers: commands.answers });
  await w.press('record');
  assert.deepEqual(commands.sent, []);
  assert.match(text(w.find('.toast-error')), /Pair your Omi first/);
});

test('while recording the foot shows the timer, the source, Pause, Marker and Finish', async t => {
  mock.timers.enable({ apis: ['Date', 'setInterval'], now: START });
  t.after(() => mock.timers.reset());
  const w = await startPendant({ state: live('recording') });
  const foot = w.foot();
  assert.match(foot, /Recording/);
  assert.match(foot, /Pendant/);
  assert.equal(text(w.find('[data-record-timer]')), '1:12');
  for (const action of ['pause-resume', 'marker', 'finish']) assert.ok(w.find(`[data-action="${action}"]`), action);
  assert.equal(text(w.find('[data-action="pause-resume"]')), 'Pause');
  assert.equal(mark(w).getAttribute('aria-label'), 'Finish');
  mock.timers.tick(3000);
  assert.equal(text(w.find('[data-record-timer]')), '1:15', 'the timer runs');
});

test('paused, the timer holds and the control offers Resume', async t => {
  mock.timers.enable({ apis: ['Date', 'setInterval'], now: START });
  t.after(() => mock.timers.reset());
  const w = await startPendant({ state: live('paused') });
  assert.match(w.foot(), /Paused/);
  assert.equal(text(w.find('[data-record-timer]')), '0:12');
  mock.timers.tick(5000);
  assert.equal(text(w.find('[data-record-timer]')), '0:12');
  assert.equal(text(w.find('[data-action="pause-resume"]')), 'Resume');
});

test('Finish waits for the stop to succeed and never ends a session after a failed stop', async () => {
  const failing = commandsFor({ stop_capture: 'error: still recording' });
  const w = await startPendant({ state: live('recording'), answers: failing.answers });
  await w.press('finish');
  assert.deepEqual(kinds(failing), ['stop_capture']);
  assert.equal(w.find('[data-action="finish"]').disabled, false, 'the control is free again');
  const good = commandsFor({});
  const again = await startPendant({ state: live('recording'), answers: good.answers });
  // The same control pressed twice before any redraw, as 0.2.10's Promise.all of two Finishes.
  const finish = again.find('[data-action="finish"]');
  finish.click();
  finish.click();
  await again.settle();
  assert.deepEqual(kinds(good), ['stop_capture', 'end_session'], 'two presses send one Finish');
});

test('the mark finishes a recording in progress', async () => {
  const commands = commandsFor({});
  const w = await startPendant({ state: live('paused'), answers: commands.answers });
  await w.press('record');
  assert.deepEqual(kinds(commands), ['stop_capture', 'end_session']);
});

test('Pause stops the capture; Resume starts it again from the session\'s source', async () => {
  const pausing = commandsFor({});
  const w = await startPendant({ state: live('recording'), answers: pausing.answers });
  await w.press('pause-resume');
  assert.deepEqual(kinds(pausing), ['stop_capture']);
  const resuming = commandsFor({});
  const again = await startPendant({ core: { settings: { source: 'mic' } }, state: live('paused', 'omi'), answers: resuming.answers });
  await again.press('pause-resume');
  assert.deepEqual(resuming.sent, [{ kind: 'start_capture', payload: { source: 'omi' } }]);
});

test('add marker sends add_marker and says it was added', async () => {
  const commands = commandsFor({});
  const w = await startPendant({ state: live('recording'), answers: commands.answers });
  await w.press('marker');
  assert.deepEqual(commands.sent, [{ kind: 'add_marker', payload: null }]);
  assert.match(text(w.find('.toast')), /Marker added/);
});

test('a result the shell does not report as failed still says the action was not done', async () => {
  const commands = commandsFor({ stop_capture: 'blocked: wedged; no device retry attempted' });
  const w = await startPendant({ state: live('recording'), answers: commands.answers });
  await w.press('finish');
  assert.deepEqual(kinds(commands), ['stop_capture']);
  assert.match(text(w.find('.toast-error')), /blocked: wedged/);
});

test('the source is chosen from the record control and is fixed while recording', async () => {
  const w = await startPendant({ core: { settings: { source: 'mic' } } });
  await w.press('source');
  const omi = w.find('.popover [data-id="omi"]');
  assert.equal(text(omi), 'Pendant');
  omi.click();
  await w.settle();
  assert.equal(w.core.settings().source, 'omi');
  assert.match(w.foot(), /Pendant/);
  const recording = await startPendant({ state: live('recording') });
  assert.equal(recording.find('[data-action="source"]').disabled, true);
});

test('in Spanish the control speaks Spanish', async () => {
  const w = await startPendant({ core: { settings: { language: 'es' } }, state: live('paused') });
  for (const words of ['En pausa', 'Continuar', 'Marca', 'Terminar', 'Colgante']) assert.ok(w.foot().includes(words), `${words} in ${w.foot()}`);
});
