// The core's pendant warnings that 0.2.10 dropped (warning rows W1 to W9), as PD-9 ruled them
// (ruled on 2026-11-20, option 3: in the app only): a banner at the sidebar's foot at the lower
// tiers, a dialog at critical, emergency and wedged, with the window brought to the front,
// again at each hourly reminder. The words are the core's own, in the app's language, with a
// line naming which limit is near, files or bytes (lesson L15). And the offer to switch source
// when the pendant's link dies (W11), as 0.2.10 drew it (app.js `modalView`, failover).
import test from 'node:test';
import assert from 'node:assert/strict';
import { startPendant, text } from '../../testing/pendant-window.js';

// The core's payloads (pipeline/storage_guard.py GUIDANCE, `_guidance_payload`, the pressure,
// health and staleness events; capture/device_sync/pipeline.py `_emit_stranded_event`), with
// shortened guidance words: the screen shows whatever words the core sends.
const guidance = (tier, presentation, more = {}) => ({ en: `Core words for ${tier}.`, es: `Palabras del core: ${tier}.`, presentation, notification: 'must_notify_repeated', ...more });
const pressure = (to, { files = 12, fill = 10, type = 'transition', presentation = 'badge', more = {} } = {}) => ({
  id: 70, kind: 'device_storage_pressure', created_at: '2026-11-20T15:41:00-07:00',
  payload: { type, from: 'normal', to, measured_tier: to, used_bytes: Math.round(fill * 5033164.8), capacity_bytes: 503316480, fill_percent: fill,
    file_count: files, guidance: guidance(to, presentation), must_notify: true, terminal: to === 'wedged', sync_succeeded: to === 'wedged' ? false : null, ...more } });
const event = (kind, payload) => ({ id: 71, kind, payload, created_at: '2026-11-20T15:41:00-07:00' });

async function window(options = {}) {
  const shown = [];
  const w = await startPendant({ native: { show_main_window: () => { shown.push('show'); return null; } }, ...options });
  const banner = () => w.find('[data-pendant-warning]');
  const send = async payload => { w.core.pendant.push('event', payload); await w.settle(); };
  return { ...w, shown, banner, send, sheet: () => w.find('.sheet') };
}

test('elevated and high storage show a banner with the core\'s words and the limit that is near (W1, W2)', async () => {
  const w = await window();
  await w.send(pressure('elevated', { files: 21, fill: 12 }));
  let words = text(w.banner());
  assert.match(words, /The pendant's storage is filling up/);
  assert.match(words, /Core words for elevated\./);
  assert.match(words, /21 recordings on the pendant: the count is near its limit/);
  assert.ok(!w.sheet(), 'no dialog below critical');
  assert.deepEqual(w.shown, [], 'the window is not brought forward');
  await w.send(pressure('high', { files: 8, fill: 72, presentation: 'os_notification' }));
  words = text(w.banner());
  assert.match(words, /The pendant's storage is high/);
  assert.match(words, /72% of its space used: the space is near its limit/);
  assert.doesNotMatch(words, /elevated/);
});

test('at critical and emergency a dialog opens and the window comes to the front, again at each reminder (W3, W4)', async () => {
  const w = await window();
  await w.send(pressure('critical', { files: 41, fill: 30, presentation: 'foreground_dialog' }));
  let words = text(w.sheet());
  assert.match(words, /The pendant may lose recordings/);
  assert.match(words, /Core words for critical\./);
  assert.match(words, /41 recordings on the pendant/);
  assert.deepEqual(w.shown, ['show']);
  await w.press('understood', w.sheet());
  assert.ok(!w.sheet());
  await w.send(pressure('critical', { files: 41, fill: 30, type: 'reminder', presentation: 'foreground_dialog' }));
  assert.ok(w.sheet(), 'the hourly reminder opens it again');
  assert.deepEqual(w.shown, ['show', 'show']);
  await w.send(pressure('emergency', { files: 47, fill: 30, presentation: 'foreground_dialog' }));
  words = text(w.sheet());
  assert.equal(w.doc.querySelectorAll('.sheet').length, 1, 'one dialog, the newest');
  assert.match(words, /Do not switch the pendant off/);
  assert.match(words, /Core words for emergency\./);
});

// Closing the window only hides it (main.rs, prevent_close), so a dialog the user never answered
// is still open in the hidden page when the next hourly reminder of its tier arrives.
test('a reminder while the dialog is still open brings the window forward again (W3, W4, W5)', async () => {
  const w = await window();
  await w.send(pressure('critical', { files: 41, fill: 30, presentation: 'foreground_dialog' }));
  assert.deepEqual(w.shown, ['show']);
  await w.send(pressure('critical', { files: 41, fill: 30, type: 'reminder', presentation: 'foreground_dialog' }));
  assert.deepEqual(w.shown, ['show', 'show'], 'the critical reminder brings the window forward');
  assert.equal(w.doc.querySelectorAll('.sheet').length, 1, 'still one dialog');
  await w.send(pressure('wedged', { files: 99, fill: 99, presentation: 'foreground_dialog_terminal' }));
  assert.deepEqual(w.shown, ['show', 'show', 'show']);
  await w.send(pressure('wedged', { files: 99, fill: 99, type: 'reminder', presentation: 'foreground_dialog_terminal' }));
  assert.deepEqual(w.shown, ['show', 'show', 'show', 'show'], 'the wedged reminder brings the window forward');
  assert.equal(w.doc.querySelectorAll('.sheet').length, 1, 'still one dialog');
});

test('wedged is a dialog that never reads as success (W5)', async () => {
  const w = await window();
  await w.send(pressure('wedged', { files: 99, fill: 99, presentation: 'foreground_dialog_terminal' }));
  const words = text(w.sheet());
  assert.match(words, /The pendant's storage appears stuck/);
  assert.match(words, /Nothing was synced/);
  assert.doesNotMatch(words, /synced successfully|is safe/i);
  assert.deepEqual(w.shown, ['show']);
  await w.send(event('device_storage_health', { from: 'degraded', to: 'wedged', retry_allowed: false, terminal: true, guidance: guidance('wedged', 'foreground_dialog_terminal'), sync_succeeded: false }));
  assert.equal(w.doc.querySelectorAll('.sheet').length, 1, 'the health event of the same wedge opens no second dialog');
});

test('storage falling back to normal clears the banner', async () => {
  const w = await window();
  await w.send(pressure('high', { fill: 72 }));
  assert.ok(w.banner());
  await w.send(pressure('normal', { fill: 20 }));
  assert.ok(!w.banner());
});

test('degraded storage health shows a banner with the core\'s words for it (W6)', async () => {
  const w = await window();
  const degraded = { en: 'A device command timed out (core words).', es: 'Un comando agotó el tiempo (palabras del core).' };
  await w.send(event('device_storage_health', { from: 'healthy', to: 'degraded', retry_allowed: false, terminal: false, guidance: guidance('normal', 'status', { degraded }), sync_succeeded: null }));
  assert.match(text(w.banner()), /The pendant's storage needs attention/);
  assert.match(text(w.banner()), /A device command timed out \(core words\)\./);
  await w.send(event('device_storage_health', { from: 'degraded', to: 'healthy', retry_allowed: true, terminal: false, guidance: guidance('normal', 'status'), sync_succeeded: null }));
  assert.ok(!w.banner());
});

test('a pendant not seen for a day, then for days, shows how long and how full it may be (W7, W8)', async () => {
  const w = await window();
  const stale = (to, hours) => event('device_storage_staleness', { from: 'fresh', to, age_hours: hours, reasons: ['unseen'], last_seen_at: 1795100000, last_drain_ok_at: null,
    projected_fill_percent: 63.5, projected_file_count: 34, projected_tier: 'high', projection_assumes_worn: true,
    guidance: { en: 'Bring the device near this Mac and allow sync to complete.', es: 'Acerca el dispositivo a esta Mac y permite que termine la sincronización.' }, must_notify: true });
  await w.send(stale('notice', 25.2));
  let words = text(w.banner());
  assert.match(words, /The pendant has not synced for 25 hours/);
  assert.match(words, /If it was worn, it may now hold about 34 recordings and 64% of its space/);
  assert.match(words, /Bring the device near this Mac and allow sync to complete\./);
  await w.send(stale('escalating:2', 73.4));
  words = text(w.banner());
  assert.match(words, /The pendant has not synced for 3 days/);
  await w.send(event('device_storage_staleness', { from: 'escalating:2', to: 'fresh', age_hours: null, must_notify: false, guidance: {} }));
  assert.ok(!w.banner());
});

test('a pull cut short shows the core\'s words of what was saved, until dismissed (W9)', async () => {
  const w = await window();
  await w.send(event('stranded_pull', { device_id: 'default', file_ts: 1795100000, staged_bytes: 4096, expected_bytes: 65536, deficit_bytes: 61440,
    recovered_fraction: 0.0625, parseable_frames: 12, recoverable: true,
    en: 'A device recording was interrupted and could not be completed. 4096 of 65536 bytes were saved and the device copy is gone.',
    es: 'Una grabación del dispositivo se interrumpió y no pudo completarse. Se guardaron 4096 de 65536 bytes.', presentation: 'os_notification', notification: 'must_notify' }));
  assert.match(text(w.banner()), /A pendant recording was cut short/);
  assert.match(text(w.banner()), /4096 of 65536 bytes were saved/);
  await w.press('dismiss-warning', w.banner());
  assert.ok(!w.banner());
});

test('the warnings speak Spanish, with the core\'s Spanish words', async () => {
  const w = await window({ core: { settings: { language: 'es' } } });
  await w.send(pressure('high', { files: 31, fill: 20 }));
  assert.match(text(w.banner()), /El almacenamiento del colgante está alto/);
  assert.match(text(w.banner()), /Palabras del core: high\./);
  assert.match(text(w.banner()), /31 grabaciones en el colgante/);
  await w.send(pressure('emergency', { files: 47, fill: 20 }));
  assert.match(text(w.sheet()), /No apagues el colgante/);
});

test('the offer to continue with the mic opens in front and each answer is sent (W11)', async () => {
  const w = await window();
  await w.send(event('failover_offer', { session_id: 900, dead_segment_id: 77, dead_source: 'omi', grace_s: 25, grace_deadline: '2099-01-01T00:00:00+00:00' }));
  const words = text(w.sheet());
  assert.match(words, /Continue recording\?/);
  assert.match(words, /The pendant connection ended\. Choose whether to continue with the built-in mic\./);
  assert.deepEqual(w.shown, ['show']);
  await w.press('accept', w.sheet());
  assert.deepEqual(w.core.pendant.calls.filter(([method]) => method === 'command').map(([, params]) => params), [{ kind: 'accept_failover', payload: { dead_segment_id: 77 } }]);
  assert.ok(!w.sheet());
  await w.send(event('failover_offer', { session_id: 900, dead_segment_id: 78, dead_source: 'omi', grace_s: 25, grace_deadline: '2099-01-01T00:00:00+00:00' }));
  await w.press('decline', w.sheet());
  assert.deepEqual(w.core.pendant.calls.filter(([method]) => method === 'command').map(([, params]) => params).at(-1), { kind: 'decline_failover', payload: { dead_segment_id: 78 } });
});

test('an offer whose grace has passed closes by itself, sending nothing', async () => {
  const w = await window();
  await w.send(event('failover_offer', { session_id: 900, dead_segment_id: 79, dead_source: 'omi', grace_s: 25, grace_deadline: '2000-01-01T00:00:00+00:00' }));
  await new Promise(done => setTimeout(done, 5));
  await w.settle();
  assert.ok(!w.sheet());
  assert.equal(w.core.pendant.calls.some(([method]) => method === 'command'), false);
});

test('the offer speaks Spanish', async () => {
  const w = await window({ core: { settings: { language: 'es' } } });
  await w.send(event('failover_offer', { session_id: 900, dead_segment_id: 80, dead_source: 'omi', grace_s: 25, grace_deadline: '2099-01-01T00:00:00+00:00' }));
  assert.match(text(w.sheet()), /¿Continuar grabando\?/);
  assert.equal(text(w.sheet().querySelector('[data-action="accept"]')), 'Continuar con micrófono');
  assert.equal(text(w.sheet().querySelector('[data-action="decline"]')), 'Terminar sesión');
});
