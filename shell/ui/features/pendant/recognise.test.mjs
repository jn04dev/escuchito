// A second pendant (UI-11, warning row W31): recognised, checked read-only, never collected
// from and never claimed. Carried from two-device.test.mjs (items 3 and 4: the recognised
// device beside the paired one with its check and actions, its last error, choosing a
// candidate by signal, a failed check, and scan, check and forget calling their own methods,
// never device.claim), recognise-panel.test.mjs (a status push redraws the panel while
// Settings is open, an unchanged panel is left alone, the scanning line of a press shows at
// once) and empty-pendant.test.mjs (the recognised device's Empty pendant).
import test from 'node:test';
import assert from 'node:assert/strict';
import { startPendant, text } from '../../testing/pendant-window.js';

const SECOND = '0A4D7E21-93BC-4F60-8E12-7C5B9D3A6F11';
const READ_AT = '2026-11-20T14:00:00-07:00';
const RECOGNISED = [{ address: SECOND, name: 'Omi', added_at: '2026-11-20T13:00:00-07:00', last_error: null,
  check: { address: SECOND, name: 'Omi', firmware_revision: '3.0.21', hardware_revision: '5.0', model_number: 'Omi CV 1',
    manufacturer: 'Based Hardware', codec_id: 21, codec_name: 'opus-fs320', battery: 87,
    services: ['0000180a-0000-1000-8000-00805f9b34fb', '19b10000-e8f2-537e-4f6c-d104768a1214'], checked_at: '2026-11-20T13:00:00-07:00' } }];
const EMPTY = { paired: null, recognised: { [SECOND]: { reason: null } }, session: { phase: 'idle' } };
const ANSWERS = { 'device.recognise.scan': () => ({ started: true }), 'device.recognise.check': () => ({ started: true }),
  'device.recognise.forget': () => ({ forgotten: true }), 'device.recognise.dismiss': () => ({ ok: true }) };

async function section(options = {}) {
  const w = await startPendant({ state: { recognition: { phase: 'idle' }, recognised_devices: RECOGNISED, empty: EMPTY }, answers: ANSWERS, ...options });
  const panel = w.mount('mountPendantSettings');
  const others = () => panel.querySelector('[data-recognise]');
  return { ...w, panel, others, words: () => text(others()), place: async more => { await w.core.pendant.set(more); await w.settle(); } };
}

test('a recognised pendant shows beside the paired one, checked and not collected from', async () => {
  const w = await section();
  assert.match(text(w.panel), /Test pendant/);
  const words = w.words();
  assert.match(words, /Recognised, not collecting/);
  for (const value of ['3.0.21', 'Omi CV 1', 'Based Hardware', 'opus-fs320', '87%', 'Last checked']) assert.ok(words.includes(value), value);
  assert.ok(w.others().querySelector(`[data-action="recognise-check"][data-address="${SECOND}"]`));
  assert.ok(w.others().querySelector(`[data-action="recognise-forget"][data-address="${SECOND}"]`));
  assert.ok(w.others().querySelector('[data-action="recognise-scan"]'));
  await w.press('services', w.others());
  assert.ok(w.words().includes('19b10000-e8f2-537e-4f6c-d104768a1214'), 'its Bluetooth services, on request');
});

test('a recognised pendant\'s last failed check is said', async () => {
  const w = await section();
  await w.place({ recognised_devices: [{ ...RECOGNISED[0], last_error: { at: '2026-11-20T14:00:00-07:00', message: 'could not connect to that device.' } }] });
  assert.match(w.words(), /Last check failed: could not connect to that device\./);
});

test('candidates show their address and signal, since every Omi has the same name', async () => {
  const w = await section();
  await w.place({ recognition: { phase: 'choose', candidates: [{ address: SECOND, name: 'Omi', rssi: -55 }, { address: 'THIRD', name: 'Omi', rssi: -80 }] } });
  const words = w.words();
  assert.match(words, /-55 dBm/);
  assert.match(words, /-80 dBm/);
  assert.ok(words.includes(SECOND) && words.includes('THIRD'));
  assert.match(words, /pick by signal/);
  assert.ok(w.others().querySelector('[data-action="recognise-check"][data-address="THIRD"]'));
});

test('each phase reads in its words, a failure with the core\'s message, and none found (W31)', async () => {
  const w = await section();
  for (const [recognition, words] of [
    [{ phase: 'scanning' }, /Looking for other Omi devices nearby/],
    [{ phase: 'checking', address: SECOND }, /Checking the device\. This only reads from it\./],
    [{ phase: 'recognised', address: SECOND }, /Device recognised\. Nothing was changed on it\./],
    [{ phase: 'failed', reason: 'check_failed', message: 'could not connect to that device. Your paired device was not touched.' }, /The check did not finish: could not connect to that device\. Your paired device was not touched\./],
    [{ phase: 'failed', reason: 'not_found' }, /No other Omi was found nearby\. Wake it, keep it close and try again\./],
  ]) {
    await w.place({ recognition });
    assert.match(w.words(), words, recognition.phase);
  }
  assert.ok(w.others().querySelector('[data-action="recognise-dismiss"]'), 'Close after a failure');
  await w.press('recognise-dismiss', w.others());
  assert.ok(w.core.pendant.calls.some(([method, params]) => method === 'device.recognise.dismiss' && JSON.stringify(params) === '{}'));
});

test('scan, check and forget call their own methods, never device.claim', async () => {
  const w = await section();
  await w.press('recognise-scan', w.others());
  assert.match(w.words(), /Looking for other Omi devices nearby/, 'the press shows its line at once');
  await w.place({ recognition: { phase: 'idle' } });
  w.others().querySelector(`[data-action="recognise-check"][data-address="${SECOND}"]`).click();
  await w.settle();
  await w.place({ recognition: { phase: 'idle' } });
  w.others().querySelector(`[data-action="recognise-forget"][data-address="${SECOND}"]`).click();
  await w.settle();
  assert.deepEqual(w.core.pendant.calls.filter(([method]) => method.startsWith('device.recognise')), [
    ['device.recognise.scan', {}], ['device.recognise.check', { address: SECOND }], ['device.recognise.forget', { address: SECOND }]]);
  assert.equal(w.core.pendant.calls.some(([method]) => method === 'device.claim'), false);
});

test('while a scan or check runs, or pairing does, the actions are off', async () => {
  const w = await section();
  await w.place({ recognition: { phase: 'checking', address: SECOND } });
  for (const action of ['recognise-scan', 'recognise-check', 'recognise-forget']) assert.equal(w.others().querySelector(`[data-action="${action}"]`).disabled, true, action);
  await w.place({ recognition: { phase: 'idle' }, device: { pairing: { phase: 'scanning' } } });
  assert.equal(w.others().querySelector('[data-action="recognise-scan"]').disabled, true, 'not while pairing');
});

test('a status push redraws the panel while the section is open; an unchanged panel is left alone', async () => {
  const w = await section();
  await w.place({ recognition: { phase: 'checking', address: SECOND } });
  assert.match(w.words(), /Checking the device/);
  const node = w.others().firstChild ?? w.others().childNodes[0];
  await w.place({ device: { battery: 60 } });
  assert.ok(w.others().childNodes[0] === node, 'a change elsewhere leaves the panel as it is');
});

test('the panel speaks Spanish', async () => {
  const w = await section({ core: { settings: { language: 'es' } } });
  assert.match(w.words(), /Reconocido, no recopila/);
  assert.match(w.words(), /Reconocer un segundo dispositivo/);
});

test('a recognised pendant\'s Empty pendant reads it on its own link first, then asks', async () => {
  const w = await section({ answers: { ...ANSWERS, 'device.empty.prepare': () => ({ started: true }), 'device.empty.confirm': () => ({ started: true }), 'device.empty.cancel': () => ({ ok: true }) } });
  const button = w.others().querySelector(`[data-empty-row="recognised"][data-address="${SECOND}"] [data-action="empty-open"]`);
  assert.equal(text(button), 'Empty pendant');
  button.click();
  assert.match(w.words(), /Reading the device\. Nothing is deleted yet\./, 'at once');
  await w.settle();
  assert.deepEqual(w.core.pendant.calls.filter(([method]) => method === 'device.empty.prepare'), [['device.empty.prepare', { address: SECOND }]]);
  await w.place({ empty: { ...EMPTY, session: { phase: 'connecting', address: SECOND, name: 'Omi', short_id: '0A4D7E21' } } });
  assert.match(w.words(), /Reading the device\. Nothing is deleted yet\./);
  await w.place({ empty: { ...EMPTY, session: { phase: 'confirm', address: SECOND, name: 'Omi', short_id: '0A4D7E21', count: 4, read_at: READ_AT, link: 'tok' } } });
  const sheet = w.find('.sheet');
  const words = text(sheet);
  for (const part of ['Empty Omi?', 'Omi (0A4D7E21)', '4 recordings', 'deleted for good', 'Delete 4 recordings']) assert.ok(words.includes(part), `${part} in ${words}`);
  assert.doesNotMatch(words, /Import first|being recorded now/);
  await w.press('empty-confirm', sheet);
  assert.deepEqual(w.core.pendant.calls.filter(([method]) => method === 'device.empty.confirm'), [['device.empty.confirm', { address: SECOND, link: 'tok' }]]);
  // Cancel in the sheet lets the held link go, with nothing deleted.
  await w.place({ empty: { ...EMPTY, session: { phase: 'confirm', address: SECOND, name: 'Omi', short_id: '0A4D7E21', count: 4, read_at: READ_AT, link: 'tok2' } } });
  await w.press('cancel', w.find('.sheet'));
  assert.deepEqual(w.core.pendant.calls.filter(([method]) => method === 'device.empty.cancel'), [['device.empty.cancel', { address: SECOND }]]);
  assert.ok(!w.find('.sheet'));
});

test('a recognised pendant\'s run, its end and a failed start show in its row', async () => {
  const w = await section();
  await w.place({ empty: { ...EMPTY, session: { phase: 'ended', state: 'ended', outcome: 'emptied', deleted: 4, remaining: 0, address: SECOND, name: 'Omi' } } });
  assert.match(w.words(), /Omi is empty: 4 recordings deleted\./);
  await w.place({ empty: { ...EMPTY, session: { phase: 'failed', address: SECOND, name: 'Omi', reason: 'connect_failed' } } });
  assert.match(w.words(), /Not started: Could not connect to the device/);
  await w.place({ empty: { ...EMPTY, recognised: { [SECOND]: { reason: 'firmware_unsupported' } } } });
  const button = w.others().querySelector('[data-empty-row="recognised"] [data-action="empty-open"]');
  assert.equal(button.disabled, true);
  assert.match(w.words(), /Its last check found firmware Escuchito does not support/);
});

test('with no pendant paired, Other devices is not offered, as in 0.2.10', async () => {
  const w = await section({ state: { device: { claimed: false, id: null, name: null }, recognition: { phase: 'idle' }, recognised_devices: [], empty: { paired: null, recognised: {}, session: {} } } });
  assert.ok(!w.others().querySelector('[data-action="recognise-scan"]'));
  assert.doesNotMatch(text(w.panel), /Other devices/);
});
