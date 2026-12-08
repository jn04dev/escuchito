import test from 'node:test';
import assert from 'node:assert/strict';
import { createRpc, CoreError } from './rpc.js';

function bridge(answer) {
  const sent = [];
  const env = { __TAURI__: { core: { invoke: async (command, args) => { sent.push([command, args]); return answer(command, args); } } } };
  return { env, sent };
}

test('a call goes to the shell as one rpc command and returns the core\'s result', async () => {
  const { env, sent } = bridge(() => ({ version: '1.0.0-dev', ok: true }));
  const rpc = createRpc(env);
  assert.deepEqual(await rpc.call('ping'), { version: '1.0.0-dev', ok: true });
  await rpc.call('library.days', { limit: 7 });
  assert.deepEqual(sent, [['rpc', { method: 'ping', params: null }], ['rpc', { method: 'library.days', params: { limit: 7 } }]]);
});

test('a refusal comes back as a CoreError with the core\'s words, not a stopped core', async () => {
  const rpc = createRpc(bridge(() => { throw 'ValueError: stop capture before claiming a device'; }).env);
  await assert.rejects(rpc.call('device.claim'), error => {
    assert.ok(error instanceof CoreError);
    assert.equal(error.message, 'ValueError: stop capture before claiming a device');
    assert.equal(error.method, 'device.claim');
    assert.equal(error.stopped, false);
    return true;
  });
});

test('the shell\'s own words for a core that is gone mark the error as a stopped core (W12)', async () => {
  for (const words of [
    'The transcription core is not running',
    'The transcription core stopped',
    'Could not start transcription core: No such file or directory (os error 2)',
    'Core is closed',
    'Core stdout is unavailable',
  ]) {
    const rpc = createRpc(bridge(() => { throw words; }).env);
    await assert.rejects(rpc.call('status'), error => error.stopped === true, words);
  }
});

test('a slow answer is not a stopped core', async () => {
  const rpc = createRpc(bridge(() => { throw 'The core did not respond in time. Check Health Check before retrying.'; }).env);
  await assert.rejects(rpc.call('health'), error => error.stopped === false);
});

test('an Error object from the bridge keeps its message', async () => {
  const rpc = createRpc(bridge(() => { throw new Error('LibraryError: id must be a recording\'s id'); }).env);
  await assert.rejects(rpc.call('library.recording', { id: 0 }), /LibraryError: id must be a recording's id/);
});

test('with no native bridge every call fails as a stopped core, and nothing throws at once', async () => {
  const rpc = createRpc({});
  assert.equal(rpc.available, false);
  const pending = rpc.call('status');
  await assert.rejects(pending, error => error instanceof CoreError && error.stopped === true);
  await assert.rejects(rpc.native('choose_files'), error => error.stopped === true);
});

test('a native command goes to the shell under its own name', async () => {
  const { env, sent } = bridge(() => ['/tmp/a.wav']);
  assert.deepEqual(await createRpc(env).native('choose_files'), ['/tmp/a.wav']);
  await createRpc(env).native('reveal_path', { path: '/tmp' });
  assert.deepEqual(sent, [['choose_files', undefined], ['reveal_path', { path: '/tmp' }]]);
});
