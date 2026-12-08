// The fake page (testing/fake.html) as the reader needs it: a kept file reaches the page
// through the asset protocol's URL, which the shell's bridge makes (convertFileSrc).
import test from 'node:test';
import assert from 'node:assert/strict';
import { createFakeCore } from '../../testing/fake-core.js';
import { installFakeTauri } from '../../testing/fake-tauri.js';

test('the fake bridge gives a kept file the asset protocol\'s URL, in the form Tauri uses over http', () => {
  const env = {};
  installFakeTauri(env, createFakeCore({ schedule: fn => fn() }));
  assert.equal(env.__TAURI__.core.convertFileSrc('/fake-core/kept/1111.m4a'), 'http://asset.localhost/%2Ffake-core%2Fkept%2F1111.m4a');
});
