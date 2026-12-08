// The pendant's card at the sidebar's foot (UI-1, UI-11): its name, whether it is connected,
// its battery, the recordings waiting on it and the last pull, as the core's `status` says.
import test from 'node:test';
import assert from 'node:assert/strict';
import { startPendant, text } from '../../testing/pendant-window.js';

const card = w => w.find('[data-pendant-card]');

test('the foot shows the pendant\'s name, connection, battery, recordings waiting and last pull', async () => {
  const w = await startPendant({ state: { empty: { paired: { last_import_at: '2026-11-20T14:05:00-07:00' }, recognised: {}, session: {} } } });
  const shown = text(card(w));
  for (const words of ['Test pendant', 'Connected', 'Battery 72%', '2 recordings waiting on the pendant', 'Last pull: Nov 20, 2:05 PM']) {
    assert.ok(shown.includes(words), `${words} in ${shown}`);
  }
});

test('the counts read in the singular and as none', async () => {
  const w = await startPendant({ state: { device: { storage_files: 1 } } });
  assert.match(text(card(w)), /1 recording waiting on the pendant/);
  await w.core.pendant.set({ device: { storage_files: 0 } });
  await w.settle();
  assert.match(text(card(w)), /No recordings waiting on the pendant/);
});

test('the card speaks Spanish when the core\'s settings say so', async () => {
  const w = await startPendant({ core: { settings: { language: 'es' } }, state: { empty: { paired: { last_import_at: null }, recognised: {}, session: {} } } });
  const shown = text(card(w));
  for (const words of ['Test pendant', 'Conectado', 'Batería 72%', '2 grabaciones esperando en el colgante', 'Aún no se ha importado nada']) {
    assert.ok(shown.includes(words), `${words} in ${shown}`);
  }
});

test('each presence the core reports reads in plain words, as in 0.2.10', async () => {
  const w = await startPendant();
  const cases = [['standby', 'Connected'], ['available', 'Available'], ['capturing', 'Recording'], ['connecting', 'Connecting'],
    ['recovery', 'Connecting'], ['away', 'Away'], ['out_of_range', 'Away'], ['storage_fault', 'Needs attention'], ['unknown', 'Unknown']];
  for (const [presence, words] of cases) {
    await w.core.pendant.set({ device: { presence } });
    await w.settle();
    assert.equal(text(w.find('[data-pendant-presence]')), words, presence);
  }
});

test('with no pendant paired the card says so and offers pairing', async () => {
  const w = await startPendant({ state: { device: { claimed: false, id: null, name: null, battery: null, storage_files: null }, empty: { paired: null, recognised: {}, session: {} } } });
  const shown = text(card(w));
  assert.match(shown, /Not paired/);
  assert.doesNotMatch(shown, /Battery|waiting on the pendant|Last pull/);
  assert.ok(w.find('[data-pendant-card] [data-action="pair"]'), 'a Pair button');
});

test('when the core has stopped the pendant reads Unavailable and nothing can be pressed', async () => {
  const w = await startPendant();
  w.core.force('core-stopped');
  await w.settle();
  const shown = text(card(w));
  assert.match(shown, /Unavailable/);
  assert.doesNotMatch(shown, /Connected|72%/);
  for (const button of card(w).querySelectorAll('button')) assert.ok(button.disabled, text(button));
});

test('a reading older than a minute is dimmed and titled with when it was read (W28)', async () => {
  const w = await startPendant({ state: { device: { battery_stale: true, storage_stale: true, battery_updated_at: '2026-11-20T15:31:00-07:00' } } });
  const battery = w.find('[data-reading="battery"]');
  assert.ok(battery.classList.contains('is-stale'));
  assert.equal(battery.getAttribute('title'), 'Last reading: Nov 20, 3:31 PM');
  assert.ok(w.find('[data-reading="waiting"]').classList.contains('is-stale'));
  await w.core.pendant.set({ device: { battery_stale: false, storage_stale: false } });
  await w.settle();
  assert.equal(w.find('[data-reading="battery"]').classList.contains('is-stale'), false);
  assert.equal(w.find('[data-reading="battery"]').getAttribute('title'), null);
});

test('with the capture process stopped the pendant reads Unknown and cannot be checked (W14)', async () => {
  const w = await startPendant({ state: { processes: { supervisor: false }, device: { presence: 'unknown' } } });
  assert.equal(text(w.find('[data-pendant-presence]')), 'Unknown');
  assert.equal(w.find('[data-action="check"]').disabled, true);
});

test('the card\'s menu offers Empty pendant, Rename and the pendant\'s settings', async () => {
  const w = await startPendant({ state: { empty: { paired: { address: '0A1B2C3D-0000-4000-8000-00000000F00D', short_id: '0A1B2C3D', name: 'Test pendant', count: 2,
    count_read_at: '2026-11-20T15:31:00-07:00', last_import_at: null, link: 'abc', reason: null, run: null }, recognised: {}, session: {} } } });
  await w.press('pendant-menu');
  assert.deepEqual([...w.doc.querySelectorAll('.popover .menu-item')].map(text), ['Empty pendant…', 'Rename pendant…', 'Pendant settings']);
  w.find('.popover [data-id="empty"]').click();
  await w.settle();
  assert.match(text(w.find('.sheet')), /Empty Test pendant\?/);
  await w.press('cancel', w.find('.sheet'));
  await w.press('pendant-menu');
  w.find('.popover [data-id="settings"]').click();
  await w.settle();
  assert.equal(w.env.location.hash, '#/settings/pendant');
});

test('from the menu, Empty pendant that the core holds off says why instead', async () => {
  const w = await startPendant({ state: { empty: { paired: { address: '0A1B2C3D-0000-4000-8000-00000000F00D', short_id: '0A1B2C3D', name: 'Test pendant', count: 0,
    count_read_at: null, last_import_at: null, link: null, reason: 'count_zero', run: null }, recognised: {}, session: {} } } });
  await w.press('pendant-menu');
  w.find('.popover [data-id="empty"]').click();
  await w.settle();
  assert.ok(!w.find('.sheet'));
  assert.match(text(w.find('.toast-error')), /Not started: No recordings are stored on this device\./);
});
