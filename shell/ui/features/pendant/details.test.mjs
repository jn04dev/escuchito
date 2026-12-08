// Settings' Pendant section (UI-11): the readings, when the pendant was last seen, its details
// as the pendant reported them, and its nickname. Carried from device-check.test.mjs ("Device
// identity unknown states": firmware and hardware shown, the boot image "Not reported", no
// versions when none were read) and app.js `saveDeviceNickname`, with the card's rule that a
// typed nickname survives background status updates.
import test from 'node:test';
import assert from 'node:assert/strict';
import { startPendant, text } from '../../testing/pendant-window.js';
import { FakeEvent } from '../../testing/fake-dom.js';

const INFO = { info: { firmware_revision: '3.0.19', hardware_revision: '5.0', checked_at: '2026-11-20T14:46:00-07:00' } };

async function settings(options = {}) {
  const w = await startPendant(options);
  return { ...w, panel: w.mount('mountPendantSettings') };
}

test('the section shows the readings and when the pendant was last seen', async () => {
  const w = await settings();
  const shown = text(w.panel);
  for (const words of ['Test pendant', 'Connected', 'Battery 72%', 'Storage used 3%', '2 recordings waiting on the pendant', 'Last seen: Nov 20, 3:31 PM']) {
    assert.ok(shown.includes(words), `${words} in ${shown}`);
  }
  await w.core.pendant.set({ device: { last_seen_at: null } });
  await w.settle();
  assert.match(text(w.panel), /Last seen time unavailable/);
});

test('the details give the versions the pendant reported, and the boot image as not reported', async () => {
  const w = await settings({ state: { device: { ...INFO, clock: { checked_at: 1795211160, verified: true, updated: false } } } });
  assert.doesNotMatch(text(w.panel), /3\.0\.19/, 'folded until asked');
  await w.press('details', w.panel);
  const shown = text(w.panel);
  for (const words of ['Advertised name Omi', 'Device ID 0A1B2C3D-0000-4000-8000-00000000F00D', 'Firmware 3.0.19', 'Hardware revision 5.0', 'Boot image Not reported',
    'A custom boot image can share the same firmware label', 'Versions read Nov 20, 2:46 PM', 'Clock last checked', 'Within 5 seconds', 'Pair another device']) {
    assert.ok(shown.includes(words), `${words} in ${shown}`);
  }
  assert.equal(w.find('[data-action="details"]').getAttribute('aria-expanded'), 'true');
  await w.core.pendant.set({ device: { battery: 70 } });
  await w.settle();
  assert.match(text(w.panel), /Firmware 3\.0\.19/, 'a status push keeps the details open');
});

test('with no versions read none are shown', async () => {
  const w = await settings({ state: { device: { info: null, clock: null } } });
  await w.press('details', w.panel);
  const shown = text(w.panel);
  assert.doesNotMatch(shown, /3\.0\.19|Versions read/);
  assert.match(shown, /Firmware Unknown/);
  assert.match(shown, /Clock last checked Unknown/);
});

test('the clock line names an update, and a failed check', async () => {
  const w = await settings({ state: { device: { clock: { checked_at: 1795211160, verified: true, updated: true } } } });
  await w.press('details', w.panel);
  assert.match(text(w.panel), /Updated and verified/);
  await w.core.pendant.set({ device: { clock: { checked_at: 1795211160, verified: false } } });
  await w.settle();
  assert.match(text(w.panel), /Check failed; will retry/);
});

test('Rename saves the nickname through device.rename for the pendant it was opened for', async () => {
  const w = await settings({ state: { device: { nickname: 'Test pendant' } } });
  await w.press('rename', w.panel);
  const field = w.find('.sheet input');
  assert.equal(field.value, 'Test pendant');
  assert.ok(w.doc.activeElement === field, 'the field has focus');
  field.value = 'Kitchen';
  await w.press('save', w.find('.sheet'));
  assert.deepEqual(w.core.pendant.calls.filter(([method]) => method === 'device.rename'),
    [['device.rename', { device_id: '0A1B2C3D-0000-4000-8000-00000000F00D', name: 'Kitchen' }]]);
  assert.ok(!w.find('.sheet'), 'the sheet closes once saved');
});

test('a typed nickname survives status updates while the sheet is open', async () => {
  const w = await settings();
  await w.press('rename', w.panel);
  const field = w.find('.sheet input');
  field.value = 'Half typed';
  for (const battery of [71, 70, 69]) await w.core.pendant.set({ device: { battery, presence: 'standby' } });
  await w.settle();
  assert.ok(w.find('.sheet input') === field);
  assert.equal(field.value, 'Half typed');
});

test('Enter in the field saves; a name over 64 characters is refused here and the sheet stays', async () => {
  const w = await settings();
  await w.press('rename', w.panel);
  const field = w.find('.sheet input');
  field.value = 'x'.repeat(65);
  await w.press('save', w.find('.sheet'));
  assert.match(text(w.find('.toast-error')), /64 characters or fewer/);
  assert.ok(w.find('.sheet'));
  assert.equal(w.core.pendant.calls.some(([method]) => method === 'device.rename'), false);
  field.value = `  ${'y'.repeat(64)}  `;
  field.dispatchEvent(new FakeEvent('keydown', { key: 'Enter', bubbles: true }));
  await w.settle();
  assert.deepEqual(w.core.pendant.calls.filter(([method]) => method === 'device.rename').map(([, params]) => params.name), [`  ${'y'.repeat(64)}  `],
    'sixty-four characters once trimmed are allowed; the core trims');
  assert.ok(!w.find('.sheet'));
});

test('a rename the core refuses keeps the sheet open with its words in a toast', async () => {
  const w = await settings({ answers: { 'device.rename': () => { throw new Error('AppError: the paired device changed; reopen Rename and try again'); } } });
  await w.press('rename', w.panel);
  w.find('.sheet input').value = 'Kitchen';
  await w.press('save', w.find('.sheet'));
  assert.ok(w.find('.sheet'), 'still open');
  assert.match(text(w.find('.toast-error')), /Could not save the name\. Check the pendant and try again\./);
  assert.equal(w.find('.sheet [data-action="save"]').disabled, false, 'free to try again');
});

test('the section speaks Spanish', async () => {
  const w = await settings({ core: { settings: { language: 'es' } }, state: { device: INFO } });
  await w.press('details', w.panel);
  for (const words of ['Batería 72%', 'Almacenamiento usado 3%', 'Última vez visto', 'Revisión de hardware 5.0', 'Imagen de arranque No informada', 'Renombrar colgante']) {
    assert.ok(text(w.panel).includes(words), `${words} in ${text(w.panel)}`);
  }
});
