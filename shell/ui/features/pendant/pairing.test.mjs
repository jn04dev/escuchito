// Pairing (UI-11, warning row W22): the confirm sheet, device.claim, each phase the core
// reports in claim_progress, each failure in its words with Try again, and the warning that
// pairing while a pendant is paired replaces it and empties the new one. Carried from
// two-device.test.mjs ("Pair another device warns that it replaces the paired device and
// empties the new one") and app.js `pairingText`, `beginPairing`.
import test from 'node:test';
import assert from 'node:assert/strict';
import { startPendant, text } from '../../testing/pendant-window.js';
import { refusal } from '../../testing/fake-pendant.js';

const UNPAIRED = { device: { claimed: false, id: null, name: null, nickname: null, advertised_name: null, pairing: { phase: 'idle' } }, empty: { paired: null, recognised: {}, session: {} } };
const sheet = w => w.find('.sheet');
const claim = () => ({ 'device.claim': (params, { push }) => { push('claim_progress', { phase: 'scanning' }); return { started: true }; } });

test('Pair opens a sheet that says how pairing works, and Pair in it asks the core to claim', async () => {
  const w = await startPendant({ state: UNPAIRED, answers: claim() });
  await w.press('pair');
  const words = text(sheet(w));
  assert.match(words, /Pair your Omi/);
  assert.match(words, /Keep your Omi switched on and close to this Mac/);
  assert.match(words, /tap your Omi once/);
  assert.doesNotMatch(words, /replaces/);
  assert.equal(w.doc.activeElement.dataset.action, 'cancel', 'Cancel has focus');
  await w.press('confirm-pair', sheet(w));
  assert.ok(!sheet(w));
  assert.deepEqual(w.core.pendant.calls.filter(([method]) => method === 'device.claim'), [['device.claim', {}]]);
  assert.match(w.foot(), /Scanning nearby devices/);
  const pair = w.find('[data-pendant-card] [data-action="pair"]');
  assert.equal(text(pair), 'Pairing…');
  assert.equal(pair.disabled, true);
});

test('each phase and each failure the core reports reads as 0.2.10 worded it', async () => {
  const w = await startPendant({ state: UNPAIRED, answers: claim() });
  const cases = [
    [{ phase: 'scanning' }, /Scanning nearby devices…/, 'Pairing…'],
    [{ phase: 'connecting' }, /Found Omi\. Connecting…/, 'Pairing…'],
    [{ phase: 'confirming' }, /Tap your Omi once.*You have 30 seconds\. Tap once to confirm, or double-tap to skip this device\./, 'Pairing…'],
    [{ phase: 'not_confirmed' }, /Pairing was not confirmed\./, 'Pairing…'],
    [{ phase: 'failed', reason: 'not_found' }, /No Omi was found nearby\. Keep it switched on and try again\./, 'Try again'],
    [{ phase: 'failed', reason: 'not_confirmed' }, /Pairing was not confirmed\./, 'Try again'],
    [{ phase: 'failed', reason: 'connection_failed' }, /Escuchito could not connect to that Omi\. Try again nearby\./, 'Try again'],
    [{ phase: 'failed', reason: 'something_else' }, /Pairing could not be completed\. Try again nearby\./, 'Try again'],
  ];
  for (const [pairing, words, button] of cases) {
    w.core.pendant.push('claim_progress', pairing);
    await w.settle();
    assert.match(w.foot(), words, JSON.stringify(pairing));
    assert.equal(text(w.find('[data-pendant-card] [data-action="pair"]')), button, JSON.stringify(pairing));
  }
  await w.core.pendant.set({ device: { pairing: { phase: 'failed', reason: 'not_found' } } });
  await w.settle();
  assert.match(w.foot(), /No Omi was found nearby/, 'a status push carries the phase too');
});

test('a claim the core refuses shows its words and leaves no pairing line', async () => {
  const w = await startPendant({ state: UNPAIRED, answers: { 'device.claim': () => { throw refusal('AppError', 'stop capture before claiming a device'); } } });
  await w.press('pair');
  await w.press('confirm-pair', sheet(w));
  assert.match(text(w.find('.toast-error')), /stop capture before claiming a device/);
  assert.doesNotMatch(w.foot(), /Scanning|could not connect/);
  assert.equal(text(w.find('[data-pendant-card] [data-action="pair"]')), 'Pair your Omi');
});

test('pairing while a pendant is paired says it replaces it and empties the new one', async () => {
  const w = await startPendant({ answers: claim() });
  const host = w.mount('mountPendantSettings');
  await w.press('details', host);
  await w.press('pair-another', host);
  const words = text(sheet(w));
  assert.match(words, /Replace your paired device/);
  assert.match(words, /replaces Test pendant/);
  assert.match(words, /empt/i);
  assert.match(words, /Recognise a second device/);
  assert.equal(text(sheet(w).querySelector('[data-action="confirm-pair"]')), 'Replace and pair');
  await w.press('cancel', sheet(w));
  assert.equal(w.core.pendant.calls.some(([method]) => method === 'device.claim'), false, 'Cancel claims nothing');
  const es = await startPendant({ core: { settings: { language: 'es' } } });
  const panel = es.mount('mountPendantSettings');
  await es.press('details', panel);
  await es.press('pair-another', panel);
  assert.match(text(sheet(es)), /reemplaza a Test pendant/);
});

test('the setup step explains pairing and pairs from its own button', async () => {
  const w = await startPendant({ state: UNPAIRED, answers: claim() });
  const step = w.mount('mountPairingStep');
  assert.match(text(step), /Keep your Omi switched on and close to this Mac/);
  await w.press('pair-now', step);
  assert.deepEqual(w.core.pendant.calls.filter(([method]) => method === 'device.claim').length, 1);
  assert.match(text(step), /Scanning nearby devices/);
  w.core.pendant.push('claim_progress', { phase: 'paired', candidate_name: 'Omi' });
  await w.core.pendant.set({ device: { claimed: true, id: 'X', name: 'Omi', pairing: { phase: 'paired' } } });
  await w.settle();
  assert.match(text(step), /Paired/);
  assert.match(text(step), /Omi/);
});
