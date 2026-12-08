// "Keep the pendant connected while idle" (the setting `standby_enabled`), 0.2.10's switch in
// Settings > Device (app.js:776), carried into Settings' Pendant section (coordinator ruling,
// 2026-11-24: a pendant function, so L21's; L20 embeds the section). Carried from
// settings-save.test.mjs: writes stay in order, one at a time; a failure keeps the value for
// Retry; and UI-13's visible feedback: saving, saved, or why not.
import test from 'node:test';
import assert from 'node:assert/strict';
import { startPendant, text } from '../../testing/pendant-window.js';
import { refusal } from '../../testing/fake-pendant.js';
import { FakeEvent } from '../../testing/fake-dom.js';

async function section(options = {}) {
  const w = await startPendant(options);
  const panel = w.mount('mountPendantSettings');
  const box = () => panel.querySelector('input[data-setting="standby_enabled"]');
  const status = () => text(panel.querySelector('[data-standby-status]'));
  const toggle = async () => { const input = box(); input.checked = !input.checked; input.dispatchEvent(new FakeEvent('change', { bubbles: true })); await w.settle(); };
  return { ...w, panel, box, status, toggle };
}

test('the switch shows the setting, with 0.2.10\'s words beside it', async () => {
  const w = await section();
  assert.equal(w.box().checked, true);
  const words = text(w.panel);
  assert.match(words, /Keep the pendant connected while idle/);
  assert.match(words, /While connected and idle, the Omi does not save audio/);
  const off = await section({ core: { settings: { standby_enabled: false, language: 'es' } } });
  assert.equal(off.box().checked, false);
  assert.match(text(off.panel), /Mantener el colgante conectado en espera/);
});

test('a change is saved at once, and says so', async () => {
  const w = await section();
  await w.toggle();
  assert.deepEqual(w.core.pendant.calls.filter(([method]) => method === 'settings.set'), [['settings.set', { values: { standby_enabled: false } }]]);
  assert.equal(w.core.settings().standby_enabled, false);
  assert.match(w.status(), /^Saved$/);
  assert.equal(w.box().checked, false);
});

test('writes stay in order, one at a time, the last change winning', async () => {
  let release;
  const sent = [];
  const w = await section({ answers: { 'settings.set': params => { sent.push(params.values.standby_enabled); return sent.length === 1 ? new Promise(done => { release = () => done(params.values); }) : params.values; } } });
  await w.toggle();
  assert.match(w.status(), /Saving…/);
  await w.toggle();
  assert.deepEqual(sent, [false], 'nothing more is sent while the first write is out');
  release();
  await w.settle();
  assert.deepEqual(sent, [false, true], 'then the newer value, once');
  assert.match(w.status(), /^Saved$/);
  assert.equal(w.box().checked, true);
});

test('a change undone while its write is out sends nothing more', async () => {
  let release;
  const sent = [];
  const w = await section({ answers: { 'settings.set': params => { sent.push(params.values.standby_enabled); return new Promise(done => { release = () => done(params.values); }); } } });
  await w.toggle();
  await w.toggle();
  await w.toggle();
  release();
  await w.settle();
  assert.deepEqual(sent, [false]);
});

test('a failed save says why, keeps the value and offers Retry', async () => {
  let fail = true;
  const w = await section({ answers: { 'settings.set': params => { if (fail) throw refusal('OSError', 'Disk unavailable'); return params.values; } } });
  await w.toggle();
  assert.match(w.status(), /Could not save changes: OSError: Disk unavailable/);
  assert.equal(w.box().checked, false, 'the value waits for Retry');
  fail = false;
  await w.press('retry-standby', w.panel);
  assert.match(w.status(), /^Saved$/);
  assert.deepEqual(w.core.pendant.calls.filter(([method]) => method === 'settings.set').map(([, params]) => params.values.standby_enabled), [false, false]);
});

test('while recording the core refuses the change; the switch shows the core\'s value again', async () => {
  const w = await section({ core: { state: ['recording'] } });
  await w.toggle();
  assert.match(w.status(), /settings change is unavailable while capture or transcription is active/);
  await w.press('dismiss-standby', w.panel);
  assert.equal(w.box().checked, true);
  assert.equal(w.core.settings().standby_enabled, true);
});
