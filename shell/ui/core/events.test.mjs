import test from 'node:test';
import assert from 'node:assert/strict';
import { createEvents, PUSHES } from './events.js';

// A Tauri event bus as the shell drives it: `listen(name, handler)` resolves to an unlisten
// function, and each emit hands the handler `{ event, payload }`.
function tauri() {
  const handlers = new Map();
  const env = {
    console: { errors: [], error(...args) { this.errors.push(args); } },
    __TAURI__: { event: { listen: async (name, handler) => { handlers.set(name, handler); return () => handlers.delete(name); } } },
  };
  const emit = (name, payload) => handlers.get(name)?.({ event: name, payload });
  const frame = (event, payload) => emit('core-event', { type: 'event', event, payload });
  return { env, emit, frame, handlers };
}

test('the six pushes of appendix B are the ones the core sends', () => {
  assert.deepEqual([...PUSHES].sort(), ['claim_progress', 'command_result', 'event', 'job_progress', 'library_changed', 'status']);
});

test('each push reaches its own subscribers with its payload', async () => {
  const { env, frame } = tauri();
  const events = createEvents(env);
  const heard = [];
  for (const name of PUSHES) events.on(name, payload => heard.push([name, payload]));
  assert.equal(await events.start(), true);
  frame('status', { state: 'idle' });
  frame('event', { id: 4, kind: 'failover_offer', payload: { dead_segment_id: 9 } });
  frame('command_result', { id: 3, result: 'ok' });
  frame('claim_progress', { phase: 'scanning' });
  frame('library_changed', {});
  frame('job_progress', { job_id: 1, kind: 'export.write', state: 'running', progress: { done: 1, total: 2 } });
  assert.deepEqual(heard.map(([name]) => name), ['status', 'event', 'command_result', 'claim_progress', 'library_changed', 'job_progress']);
  assert.deepEqual(heard[0][1], { state: 'idle' });
  assert.deepEqual(heard[5][1].progress, { done: 1, total: 2 });
});

test('the shell\'s core-error says whether the core stopped (W12) or sent a bad line', async () => {
  const { env, emit } = tauri();
  const events = createEvents(env);
  const heard = [];
  events.on('core-error', error => heard.push(error));
  await events.start();
  emit('core-error', 'The transcription core stopped. Quit and reopen Escuchito; saved audio is retained.');
  emit('core-error', 'Invalid response from the transcription core');
  assert.deepEqual(heard.map(error => error.stopped), [true, false]);
  assert.match(heard[0].message, /core stopped/);
});

test('an unknown push is ignored, and a failing subscriber does not stop the others', async () => {
  const { env, frame } = tauri();
  const events = createEvents(env);
  const heard = [];
  events.on('status', () => { throw new Error('broken view'); });
  events.on('status', payload => heard.push(payload));
  await events.start();
  frame('naming_prompt', { anything: true });
  frame('status', { state: 'recording' });
  assert.deepEqual(heard, [{ state: 'recording' }]);
  assert.equal(env.console.errors.length, 1);
});

test('a subscription can end, and a misspelt push name is refused at once', async () => {
  const { env, frame } = tauri();
  const events = createEvents(env);
  const heard = [];
  const off = events.on('library_changed', () => heard.push(1));
  await events.start();
  frame('library_changed', {});
  off();
  frame('library_changed', {});
  assert.equal(heard.length, 1);
  assert.throws(() => events.on('library-changed', () => {}), /unknown push/);
});

test('stop ends both listeners; with no bridge, start says so', async () => {
  const { env, handlers } = tauri();
  const events = createEvents(env);
  await events.start();
  assert.deepEqual([...handlers.keys()].sort(), ['core-error', 'core-event']);
  events.stop();
  assert.equal(handlers.size, 0);
  assert.equal(await createEvents({}).start(), false);
});

test('local emits reach subscribers too, so the shell and the fake core use one path', () => {
  const events = createEvents({});
  const heard = [];
  events.on('core-error', error => heard.push(error.stopped));
  events.emit('core-error', { message: 'The native bridge is not available', stopped: true });
  assert.deepEqual(heard, [true]);
});
