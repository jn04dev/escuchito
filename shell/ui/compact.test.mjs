import assert from 'node:assert/strict';

const listeners = new Map([['core-event', new Set()], ['core-error', new Set()]]);
const documentListeners = new Map();
const calls = [];
const commandRows = new Map();
const root = {
  _html: '',
  set innerHTML(value) { this._html = value; },
  get innerHTML() { return this._html; },
  querySelector() { return null; },
};

let status = {
  state: 'idle',
  queue: [],
  settings: { onboarding_complete: true, consent_accepted: true, source: 'mic', language: 'en' },
  device: { claimed: true, presence: 'standby', pairing: { phase: 'idle' }, battery: 80 },
};
let commandMode = 'manual';
let nextCommandId = 1;

function clone(value) {
  return JSON.parse(JSON.stringify(value));
}

function emit(name, event) {
  for (const callback of [...(listeners.get(name) || [])]) callback(event);
}

function setStatus(next) {
  status = clone(next);
  emit('core-event', {payload: {event: 'status', payload: clone(status)}});
}

function commandEvent(id, result = 'ok') {
  commandRows.set(id, {id, done_at: new Date().toISOString(), result});
}

async function invoke(command, args) {
  calls.push({ command, args });
  if (command === 'rpc' && args.method === 'status') return clone(status);
  if (command === 'rpc' && args.method === 'command.result') return commandRows.get(args.params.id) || {id: args.params.id, done_at: null, result: null};
  if (command === 'rpc' && args.method === 'command') {
    const id = nextCommandId++;
    const kind = args.params.kind;
    if (commandMode === 'auto-success') {
      if (kind === 'start_capture') status = {...status, state: 'recording', session: {duration_s: 0}};
      if (kind === 'stop_capture') status = {...status, state: 'idle', session: null};
      setTimeout(() => commandEvent(id), 0);
    } else if (commandMode === 'auto-failure') {
      setTimeout(() => commandEvent(id, 'error: simulated failure'), 0);
    }
    return {command_id: id};
  }
  if (command === 'show_main_window') return {ok: true};
  if (command === 'hide_compact_window') return {ok: true};
  throw new Error(`unexpected invoke: ${command}`);
}

globalThis.window = {__TAURI__: {
  core: {invoke},
  event: {listen: async (name, callback) => {
    listeners.get(name).add(callback);
    return () => listeners.get(name).delete(callback);
  }},
}};
globalThis.document = {
  documentElement: {lang: 'en'},
  querySelector(selector) {
    if (selector === '#compact') return root;
    return null;
  },
  addEventListener(name, callback) {
    documentListeners.set(name, callback);
  },
};

await import('./compact.js');
await new Promise(resolve => setTimeout(resolve, 10));

const click = documentListeners.get('click');
assert.ok(click, 'compact UI installs its click handler');
const clickAction = action => click({target: {closest: () => ({dataset: {action}})}});
const rpcCommands = () => calls.filter(x => x.command === 'rpc' && x.args.method === 'command').map(x => x.args.params.kind);
const clearCalls = () => calls.splice(0, calls.length);
const flush = (ms = 550) => new Promise(resolve => setTimeout(resolve, ms));
const failures = [];
const expected = (label, check) => {
  try { check(); } catch (error) { failures.push(`${label}: ${error.message}`); }
};

// Starting waits for the command result. A second click while that result is pending
// must not enqueue another start.
clearCalls();
commandMode = 'manual';
const startPromise = clickAction('record');
await flush();
assert.deepEqual(rpcCommands(), ['start_capture']);
const duplicate = clickAction('record');
await flush();
expected('busy guard blocks double-click enqueue', () => assert.deepEqual(rpcCommands(), ['start_capture']));
status = {...status, state: 'recording', session: {duration_s: 0}};
commandEvent(1);
await flush();
if (rpcCommands().length > 1) commandEvent(2);
await Promise.all([startPromise, duplicate]);

// Stop must complete before end_session is enqueued, and the control remains busy while
// both lifecycle rows are completing.
  clearCalls();
  setStatus({...status, state: 'recording', session: {duration_s: 1}});
assert.match(root.innerHTML, /data-action="record"\s+aria-label="Stop"/, 'Stop remains enabled during recording');
  commandMode = 'manual';
  const stopPromise = clickAction('record');
  await flush();
  assert.deepEqual(rpcCommands(), ['stop_capture']);
commandEvent(nextCommandId - 1);
assert.deepEqual(rpcCommands(), ['stop_capture'], 'end_session is not enqueued before stop completes');
await flush();
assert.deepEqual(rpcCommands(), ['stop_capture', 'end_session']);
const duplicateStop = clickAction('record');
await flush();
assert.deepEqual(rpcCommands(), ['stop_capture', 'end_session'], 'control stays busy while end_session completes');
await duplicateStop;
commandEvent(nextCommandId - 1);
await stopPromise;

// A failed stop must not enqueue end_session; after the failure, a later attempt remains
// possible rather than leaving the compact control permanently wedged.
clearCalls();
setStatus({...status, state: 'recording', session: {duration_s: 1}});
commandMode = 'manual';
const failedStop = clickAction('record');
await flush();
assert.deepEqual(rpcCommands(), ['stop_capture']);
commandEvent(nextCommandId - 1, 'error: simulated failure');
await flush();
if (rpcCommands().includes('end_session')) commandEvent(nextCommandId - 1);
await failedStop;
expected('failed stop must not enqueue end_session', () => assert.deepEqual(rpcCommands(), ['stop_capture']));
const retryStop = clickAction('record');
await flush();
expected('failed stop can be retried', () => assert.deepEqual(rpcCommands(), ['stop_capture', 'stop_capture']));
commandEvent(nextCommandId - 1);
await flush();
expected('successful retry proceeds to end_session', () => assert.deepEqual(rpcCommands(), ['stop_capture', 'stop_capture', 'end_session']));
commandEvent(nextCommandId - 1);
await retryStop;

// A recording that ended because the microphone stopped (ESC-2) says so until the next one.
setStatus({...status, state: 'idle', session: null, mic_stopped: true});
expected('a stopped microphone is an alert', () => assert.match(root.innerHTML, /role="alert">Microphone stopped\./));
setStatus({...status, mic_stopped: false});
expected('the alert goes with the next recording', () => assert.doesNotMatch(root.innerHTML, /Microphone stopped/));

// Consent, onboarding, and pairing gates must prevent capture enqueueing locally.
for (const gated of [
  {...status, state: 'idle', settings: {...status.settings, onboarding_complete: false, consent_accepted: true}},
  {...status, state: 'idle', settings: {...status.settings, onboarding_complete: true, consent_accepted: false}},
  {...status, state: 'idle', settings: {...status.settings, onboarding_complete: true, consent_accepted: true, source: 'omi'}, device: {...status.device, claimed: false}},
  {...status, state: 'idle', settings: {...status.settings, onboarding_complete: true, consent_accepted: true}, device: {...status.device, claimed: true, pairing: {phase: 'confirming'}}},
]) {
  clearCalls();
  setStatus(gated);
  const gatedClick = clickAction('record');
  await flush();
  expected(`capture is blocked for gate ${JSON.stringify(gated)}`, () => assert.deepEqual(rpcCommands(), []));
  if (rpcCommands().length) {
    commandEvent(nextCommandId - 1);
    await gatedClick;
  }
}

// An unpaired microphone is a valid local source and may start capture.
clearCalls();
setStatus({...status, state: 'idle', settings: {...status.settings, onboarding_complete: true, consent_accepted: true, source: 'mic'}, device: {...status.device, claimed: false, pairing: {phase: 'idle'}}});
commandMode = 'manual';
const micStart = clickAction('record');
await flush();
assert.deepEqual(rpcCommands(), ['start_capture'], 'unpaired microphone remains available');
commandEvent(nextCommandId - 1);
await micStart;

// The open-main action remains available when the RPC status path is offline.
clearCalls();
const originalInvoke = globalThis.window.__TAURI__.core.invoke;
globalThis.window.__TAURI__.core.invoke = async (command, args) => {
  if (command === 'rpc' && args.method === 'status') throw new Error('core offline');
  return originalInvoke(command, args);
};
emit('core-error', {event: 'core-error'});
await clickAction('open');
assert.ok(calls.some(x => x.command === 'show_main_window'), 'open-main works while core is offline');

if (failures.length) {
  throw new Error(`compact UI tests found ${failures.length} failure(s):\n${failures.join('\n')}`);
}
console.log('compact UI lifecycle tests passed');
