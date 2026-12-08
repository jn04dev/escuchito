// The fake core gives the storage guard's three `status` fields and `summary.reason` the JSON
// types the core does, in both of their states (core-answers.json `field_types`, kept by
// conformance/core_field_types.py): unmeasured, null (a fresh home, where the guard has not
// run: the fake's first-run setup; a summary that is not unavailable), and measured, a string
// (the guard has read the pendant: the fake's other states; an unavailable summary).
// conformance.test.mjs compares these fields' names; this compares their types.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createFakeCore } from './fake-core.js';

const CORE = JSON.parse(fs.readFileSync(path.join(path.dirname(fileURLToPath(import.meta.url)), 'conformance', 'core-answers.json'), 'utf8'));
const FIELDS = ['device.storage_pressure_tier', 'device.storage_health', 'device.storage_staleness', 'summary.reason'];
// A value's JSON type as core_answers.py `tree` names a scalar's (and `undefined` for none).
const type = value => (value === null ? 'null' : Array.isArray(value) ? 'array' : typeof value);

// Each field's type in the fake's answers, read from a fake core `make` makes.
async function fieldTypes(make = createFakeCore) {
  const read = async (state, id) => {
    const core = make({ state });
    const answers = { device: (await core.call('status')).device, summary: (await core.call('library.recording', { id })).summary };
    return Object.fromEntries(FIELDS.map(key => [key, type(answers[key.split('.')[0]][key.split('.')[1]])]));
  };
  return { unmeasured: await read(['onboarding'], 101), measured: await read([], 114) };
}

test('the fake core gives the guard\'s three status fields and summary.reason the JSON types the core does, unmeasured and measured', async () => {
  assert.deepEqual(await fieldTypes(), CORE.field_types);
});

test('a fake core that answers 42 or {} for one of those fields fails that comparison, at that field', async () => {
  for (const key of FIELDS) {
    for (const wrong of [42, {}]) {
      const [head, field] = key.split('.');
      const make = options => {
        const core = createFakeCore(options);
        const call = core.call;
        core.call = async (method, params) => { const answer = await call(method, params); if (answer[head]) answer[head][field] = wrong; return answer; };
        return core;
      };
      const types = await fieldTypes(make);
      assert.notDeepEqual(types, CORE.field_types, `${key} as ${JSON.stringify(wrong)}`);
      assert.deepEqual(types, Object.fromEntries(Object.entries(CORE.field_types).map(([state, kept]) => [state, { ...kept, [key]: type(wrong) }])));
    }
  }
});
