// The two fields the core added for the warnings and for SUM-2, in the fake core's answers:
// `status` carries the storage guard's tier, health and staleness for the synthetic pendant,
// and `library.recording` the reason an unavailable summary gives, null otherwise, as the
// core's library/query.py `_unavailable_reason` reads it. conformance.test.mjs checks their
// names against the core's and conformance-types.test.mjs their JSON types, unmeasured and
// measured; this checks their values.
import test from 'node:test';
import assert from 'node:assert/strict';
import { createFakeCore } from './fake-core.js';

test('status carries the storage guard\'s verdicts for the synthetic pendant\'s readings', async () => {
  const { device } = await createFakeCore().call('status');
  assert.deepEqual([device.storage_files, device.storage_pressure_tier, device.storage_health, device.storage_staleness],
    [2, 'normal', 'healthy', 'fresh']);
});

test('an unavailable summary says why, and no other summary has a reason', async () => {
  const core = createFakeCore();
  const reason = async id => (await core.call('library.recording', { id })).summary.reason;
  assert.equal(await reason(114), 'appleIntelligenceNotEnabled');
  assert.deepEqual(await Promise.all([101, 102, 104, 109, 113].map(reason)), [null, null, null, null, null]);
});

// The core's rule (`_unavailable_reason`): a reason is a non-empty string, else null. Each
// fixture is the unavailable recording 114 with its reason missing, empty or not a string.
test('an unavailable summary whose reason is missing, empty or not a string answers null, as the core does', async () => {
  const answered = [];
  for (const stored of [undefined, '', 123, {}]) {
    const core = createFakeCore();
    const { summary } = core.data.recordings.find(r => r.id === 114);
    if (stored === undefined) delete summary.reason; else summary.reason = stored;
    answered.push((await core.call('library.recording', { id: 114 })).summary.reason);
  }
  assert.deepEqual(answered, [null, null, null, null]);
});

test('a retried unavailable summary is pending, and its reason goes with the state', async () => {
  const core = createFakeCore();
  await core.call('library.retry_summary', { id: 114 });
  const { summary } = await core.call('library.recording', { id: 114 });
  assert.deepEqual([summary.status, summary.reason], ['pending', null]);
});
