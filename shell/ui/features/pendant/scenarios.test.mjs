// The pendant states the renders use (testing/pendant-scenarios.js): each one draws the foot
// and Settings' Pendant section in both languages, and each event of a render shows.
import test from 'node:test';
import assert from 'node:assert/strict';
import { startPendant, text } from '../../testing/pendant-window.js';
import { PENDANT_EVENTS, PENDANT_SCENARIOS, pendantScenario } from '../../testing/pendant-scenarios.js';
import { createFakeCore } from '../../testing/fake-core.js';

test('every pendant scenario draws the foot and the section, in English and Spanish', async () => {
  for (const [name, state] of Object.entries(PENDANT_SCENARIOS)) {
    for (const language of ['en', 'es']) {
      const w = await startPendant({ core: { settings: { language } }, state: state() });
      assert.ok(w.foot().length > 20, `${name} ${language}: ${w.foot()}`);
      assert.ok(text(w.mount('mountPendantSettings')).length > 20, name);
    }
  }
});

test('every render event shows something: a banner, a dialog or a toast', async () => {
  for (const [name, event] of Object.entries(PENDANT_EVENTS)) {
    const w = await startPendant();
    w.core.pendant.push('event', event);
    await w.settle();
    assert.ok(w.find('[data-pendant-warning]') || w.find('.sheet') || w.find('.toast'), name);
  }
});

test('a render\'s address names its pendant state', async () => {
  const core = pendantScenario(createFakeCore(), '?lang=es&pendant=unpaired');
  assert.equal((await core.call('status')).device.claimed, false);
  assert.equal((await pendantScenario(createFakeCore(), '?pendant=nothing-known').call('status')).device.claimed, true);
});
