import test from 'node:test';
import assert from 'node:assert/strict';
import { createFakeCore, STOPPED_TEXT } from './fake-core.js';
import { installFakeTauri, scenarioFromQuery } from './fake-tauri.js';
import { createRpc } from '../core/rpc.js';
import { createEvents } from '../core/events.js';

function setup(options = {}) {
  const timers = [];
  const core = createFakeCore({ ...options, schedule: fn => timers.push(fn) });
  const env = { console };
  const fake = installFakeTauri(env, core);
  const run = () => { while (timers.length) timers.shift()(); };
  return { env, core, fake, run };
}

test('rpc goes to the fake core, and a refusal comes back as the shell sends it: a plain string', async () => {
  const { env } = setup();
  const { invoke } = env.__TAURI__.core;
  assert.equal((await invoke('rpc', { method: 'ping', params: null })).ok, true);
  await assert.rejects(invoke('rpc', { method: 'library.recording', params: { id: 999 } }), reason => reason === 'LibraryError: recording 999 not found');
});

test('the front end\'s own bridge reads the fake exactly as it reads the shell', async () => {
  const { env, core, run } = setup({ state: ['recording'] });
  const rpc = createRpc(env);
  const events = createEvents(env);
  const heard = [];
  events.on('claim_progress', payload => heard.push(payload.phase));
  events.on('core-error', error => heard.push(error.stopped ? 'stopped' : 'bad line'));
  await events.start();
  await assert.rejects(rpc.call('device.claim'), error => error.message === 'AppError: stop capture before claiming a device' && !error.stopped);
  await rpc.call('command', { kind: 'stop_capture' });
  run();
  // Stop leaves the session open; the core still refuses a claim until Finish (app_service.py:536).
  await assert.rejects(rpc.call('device.claim'), error => error.message === 'AppError: stop capture before claiming a device');
  await rpc.call('command', { kind: 'end_session' });
  run();
  await rpc.call('device.claim');
  run();
  core.force('core-stopped');
  await assert.rejects(rpc.call('status'), error => error.stopped === true);
  assert.deepEqual(heard, ['scanning', 'failed', 'stopped']);
});

test('pushes arrive as core-event frames, and a stop as the shell\'s core-error text', async () => {
  const { env, core, run } = setup();
  const frames = [];
  await env.__TAURI__.event.listen('core-event', event => frames.push(event));
  await env.__TAURI__.event.listen('core-error', event => frames.push(event));
  core.force('transcription-stopped');
  run();
  core.force('core-stopped');
  assert.equal(frames[0].event, 'core-event');
  assert.deepEqual([frames[0].payload.type, frames[0].payload.event], ['event', 'status']);
  assert.equal(frames[0].payload.payload.transcription_stopped, true);
  assert.deepEqual(frames[1], { event: 'core-error', payload: STOPPED_TEXT });
});

test('a core forced stopped from the start answers nothing, as when it died before the window listened', async () => {
  const { env } = setup({ state: ['core-stopped'] });
  await assert.rejects(env.__TAURI__.core.invoke('rpc', { method: 'status' }), reason => reason === 'The transcription core is not running');
});

test('the shell\'s own commands and the window\'s appearance calls are answered and kept', async () => {
  const { env, fake } = setup();
  assert.deepEqual(await env.__TAURI__.core.invoke('choose_files'), []);
  assert.equal(await env.__TAURI__.core.invoke('choose_folder'), null);
  await assert.rejects(env.__TAURI__.core.invoke('format_disk'), /not found/);
  const win = env.__TAURI__.window.getCurrentWindow();
  await win.setTheme('dark');
  await win.setBackgroundColor('#1A1714');
  assert.deepEqual(fake.windowCalls, [['setTheme', 'dark'], ['setBackgroundColor', '#1A1714']]);
});

test('a render\'s scenario comes from the page address', () => {
  assert.deepEqual(scenarioFromQuery('?lang=es&theme=dark&state=no-model,low-disk&library=empty'),
    { settings: { language: 'es', appearance: 'dark' }, state: ['no-model', 'low-disk'], empty: true });
  assert.deepEqual(scenarioFromQuery(''), { settings: { language: 'en', appearance: 'light' }, state: [], empty: false });
});
