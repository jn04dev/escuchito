// Empty pendant for the paired pendant (UI-11; rulings D52, D58; warning rows W29 and
// W30), in Settings' Pendant section. Carried from empty-pendant.test.mjs: the button named as
// on the phone, every reason it is off in English and Spanish, the confirmation (the device,
// the count, what is lost, Import first, Cancel first and focused), a count that changed, a
// refusal in words, progress, Cancel, contact lost, and every end. The recognised device's
// half is in empty-recognised.test.mjs.
import test from 'node:test';
import assert from 'node:assert/strict';
import { startPendant, text } from '../../testing/pendant-window.js';
import en from '../../i18n/pendant.en.js';
import es from '../../i18n/pendant.es.js';

const PAIRED = '0A1B2C3D-0000-4000-8000-00000000F00D';
const READ_AT = '2026-11-20T14:00:00-07:00';
const paired = (more = {}) => ({ address: PAIRED, short_id: '0A1B2C3D', name: 'Test pendant', count: 12, count_read_at: READ_AT,
  last_import_at: '2026-11-20T13:00:00-07:00', link: 'abc123', reason: null, run: null, ...more });
const placed = (more = {}) => ({ device: { storage_files: 12 }, empty: { paired: paired(more), recognised: {}, session: { phase: 'idle' } } });

async function section(options = {}) {
  const w = await startPendant({ state: placed(), ...options });
  const panel = w.mount('mountPendantSettings');
  const row = () => text(panel.querySelector('[data-empty-row="paired"]'));
  const button = () => panel.querySelector('[data-empty-row="paired"] [data-action="empty-open"]');
  const setPaired = async more => { await w.core.pendant.set({ empty: { paired: paired(more), recognised: {}, session: { phase: 'idle' } } }); await w.settle(); };
  return { ...w, panel, row, button, setPaired, sheet: () => w.find('.sheet') };
}

test('Empty pendant is offered for the paired pendant, named as on the phone', async () => {
  const w = await section();
  assert.equal(w.button().dataset.route, 'paired');
  assert.equal(w.button().dataset.address, PAIRED);
  assert.equal(text(w.button()), 'Empty pendant');
  assert.equal(w.button().disabled, false);
  const spanish = await section({ core: { settings: { language: 'es' } } });
  assert.equal(text(spanish.button()), 'Vaciar colgante');
});

test('every reason it is off reads in English and Spanish, and the button is off', async () => {
  const REASONS = ['supervisor_down', 'claiming', 'run_active', 'busy', 'not_connected', 'refused_firmware', 'refused_shape',
    'identity_unread', 'firmware_unsupported', 'importing', 'preparing', 'count_unknown', 'count_zero'];
  for (const [language, table] of [['en', en], ['es', es]]) {
    const w = await section({ core: { settings: { language } } });
    for (const reason of REASONS) {
      await w.setPaired({ reason });
      const key = `emptyReason_${reason}`;
      assert.ok(table[key], `${language} ${key}`);
      assert.equal(w.button().disabled, true, reason);
      assert.ok(w.row().includes(table[key]), `${language} ${reason}: ${w.row()}`);
    }
  }
  const w = await section();
  for (const [reason, words] of [['importing', /An import is running\. Try again when it ends\./],
    ['count_unknown', /The recording count was not read\. Use Check pendant, then try again\./],
    ['count_zero', /No recordings are stored on this device\./]]) {
    await w.setPaired({ reason });
    assert.match(w.row(), words);
  }
  await w.setPaired({ reason: 'identity_unread' });
  assert.match(w.row(), /could not read this device's firmware/);
  assert.doesNotMatch(w.row(), /does not run the supported firmware/, 'an identity not read is not the wrong firmware');
});

test('the confirmation names the pendant, the count and what is lost, with Cancel first and focused', async () => {
  const w = await section();
  await w.press('empty-open', w.panel);
  const words = text(w.sheet());
  for (const part of ['Empty Test pendant?', 'Test pendant (0A1B2C3D)', '12 recordings', 'deleted for good', 'This cannot be undone.',
    'including the one being recorded now', 'Last import: Nov 20, 1:00 PM', 'Import first', 'Delete 12 recordings']) {
    assert.ok(words.includes(part), `${part} in ${words}`);
  }
  const actions = [...w.sheet().querySelectorAll('.sheet-actions button')].map(button => button.dataset.action);
  assert.deepEqual(actions, ['cancel', 'empty-import-first', 'empty-confirm']);
  assert.ok(w.sheet().querySelector('[data-action="empty-confirm"]').classList.contains('button-danger'));
  assert.equal(w.doc.activeElement.dataset.action, 'cancel');
  await w.press('cancel', w.sheet());
  assert.equal(w.core.pendant.calls.some(([method]) => method.startsWith('device.empty')), false, 'Cancel deletes nothing');
});

test('with no import finished yet the confirmation says so', async () => {
  const w = await section({ state: placed({ last_import_at: null }) });
  await w.press('empty-open', w.panel);
  assert.match(text(w.sheet()), /No import has finished yet/);
});

test('a count that changed while the sheet was open is shown, and nothing is sent until confirmed again', async () => {
  const w = await section({ answers: { 'device.empty.start': () => ({ started: true }) } });
  await w.press('empty-open', w.panel);
  await w.setPaired({ count: 13 });
  await w.press('empty-confirm', w.sheet());
  assert.equal(w.core.pendant.calls.filter(([method]) => method === 'device.empty.start').length, 0);
  const words = text(w.sheet());
  assert.ok(words.includes('Delete 13 recordings') && words.includes('The count changed to 13'), words);
  await w.press('empty-confirm', w.sheet());
  assert.deepEqual(w.core.pendant.calls.filter(([method]) => method === 'device.empty.start'), [['device.empty.start', { address: PAIRED, link: 'abc123', count: 13 }]]);
  assert.ok(!w.sheet(), 'closed once started');
});

test('Import first runs Check pendant and closes the sheet', async () => {
  const w = await section();
  await w.press('empty-open', w.panel);
  await w.press('empty-import-first', w.sheet());
  assert.ok(!w.sheet());
  assert.deepEqual(w.core.pendant.calls.filter(([method]) => method === 'command').map(([, params]) => params.kind), ['sync_now']);
});

test('a start the core refuses is said, in words, in the sheet', async () => {
  const w = await section({ answers: { 'device.empty.start': () => ({ started: false, reason: 'importing' }) } });
  await w.press('empty-open', w.panel);
  await w.press('empty-confirm', w.sheet());
  assert.ok(w.sheet(), 'still open');
  assert.match(text(w.sheet()), /Not started: An import is running\./);
});

test('the confirmation speaks Spanish', async () => {
  const w = await section({ core: { settings: { language: 'es' } }, state: placed({ count: 13 }) });
  await w.press('empty-open', w.panel);
  const words = text(w.sheet());
  for (const part of ['¿Vaciar Test pendant?', '13 grabaciones', 'para siempre', 'Importar primero', 'Borrar 13 grabaciones', 'incluida la que se está grabando ahora']) {
    assert.ok(words.includes(part), `${part} in ${words}`);
  }
});

test('progress, Cancel and contact lost read as 0.2.10 worded them', async () => {
  const w = await section({ answers: { 'device.empty.cancel': () => ({ ok: true }) } });
  await w.setPaired({ run: { state: 'starting' } });
  assert.match(w.row(), /Starting/);
  await w.setPaired({ run: { state: 'running', deleted: 3, remaining: 9, first_count: 12 } });
  assert.match(w.row(), /Deleting: 3 deleted, 9 left by the last count\./);
  const cancel = w.panel.querySelector('[data-action="empty-cancel-run"]');
  assert.equal(cancel.dataset.address, PAIRED);
  await w.press('empty-cancel-run', w.panel);
  assert.deepEqual(w.core.pendant.calls.filter(([method]) => method === 'device.empty.cancel'), [['device.empty.cancel', { address: PAIRED }]]);
  await w.setPaired({ run: { state: 'stopping', deleted: 3, remaining: 9 } });
  assert.match(w.row(), /Stopping after the delete in flight: 3 deleted so far\./);
  assert.equal(w.panel.querySelector('[data-action="empty-cancel-run"]').disabled, true);
  // Contact lost (ruling C13): the run may still be deleting, so Cancel stays.
  await w.setPaired({ run: { state: 'running', deleted: 3, remaining: 9, stale: true } });
  assert.match(w.row(), /Contact lost/);
  assert.ok(w.panel.querySelector('[data-action="empty-cancel-run"]'));
  assert.ok(!w.panel.querySelector('[data-empty-row="paired"] [data-action="empty-open"]'));
});

test('every end of a run reads in English and Spanish, with Close', async () => {
  const ends = [
    [{ outcome: 'emptied', deleted: 12, remaining: 0 }, 'Test pendant is empty: 12 recordings deleted.', 'Test pendant está vacío: se borraron 12 grabaciones.'],
    [{ outcome: 'emptied', deleted: 1, remaining: 0 }, 'Test pendant is empty: 1 recording deleted.', 'Test pendant está vacío: se borró 1 grabación.'],
    [{ outcome: 'emptied', deleted: 0, remaining: 0 }, 'Test pendant was already empty: nothing was deleted.', 'Test pendant ya estaba vacío: no se borró nada.'],
    [{ outcome: 'cancelled', deleted: 4, remaining: 8 }, 'Cancelled: 4 deleted, 8 left by the last count.', 'Cancelado: 4 borradas, quedan 8 según el último conteo.'],
    [{ outcome: 'link_lost', deleted: 2, remaining: 10, delete_unanswered: true }, 'The connection to Test pendant ended: 2 deleted, 10 left by the last count.', 'La conexión con Test pendant terminó'],
    [{ outcome: 'stopped', reason: 'no_reply', advice: 'restart', deleted: 1, remaining: 11, delete_unanswered: true },
      'Stopped: the device did not answer a delete within 35 seconds. 1 deleted, 11 left by the last count. Switch the device off and on, then try again.',
      'Detenido: el dispositivo no respondió a un borrado en 35 segundos.'],
    [{ outcome: 'stopped', reason: 'unexpected_reply', advice: 'report', reply: 7, deleted: 0, remaining: 12 }, 'the device answered a delete with code 7.', 'con el código 7'],
    [{ outcome: 'stopped', reason: 'status_read_failed', advice: 'try_again', deleted: 0, remaining: null },
      'Stopped: the count could not be read. 0 deleted, the count was not read. Try again.', 'no se pudo leer el conteo'],
  ];
  for (const language of ['en', 'es']) {
    const w = await section({ core: { settings: { language } }, answers: { 'device.empty.dismiss': () => ({ ok: true }) } });
    for (const [end, english, spanish] of ends) {
      await w.setPaired({ run: { state: 'ended', ...end } });
      assert.ok(w.row().includes(language === 'en' ? english : spanish), `${language}: ${w.row()}`);
      assert.ok(w.panel.querySelector('[data-action="empty-dismiss"]'));
      if (end.delete_unanswered && language === 'en') assert.ok(w.row().includes('The last delete was not answered: one more recording may be gone.'));
    }
    await w.press('empty-dismiss', w.panel);
    assert.ok(w.core.pendant.calls.some(([method]) => method === 'device.empty.dismiss'));
  }
  for (const reason of ['no_reply', 'not_ready_too_long', 'out_of_range_with_files', 'unexpected_reply', 'count_not_falling',
    'status_timeout', 'status_read_failed', 'delete_refused', 'write_failed']) for (const table of [en, es]) assert.ok(table[`emptyStop_${reason}`], reason);
  for (const advice of ['restart', 'try_again', 'report', 'nothing_more']) for (const table of [en, es]) assert.ok(table[`emptyAdvice_${advice}`], advice);
  for (const reason of ['confirmation_invalid', 'confirmation_expired', 'link_changed', 'device_changed', 'count_changed',
    'paired_device', 'not_recognised', 'connect_failed', 'probe_failed', 'link_lost', 'cancelled', 'not_started',
    'no_prepared_link', 'runtime_unresponsive', 'no_run']) for (const table of [en, es]) assert.ok(table[`emptyReason_${reason}`], reason);
  const w = await section();
  await w.setPaired({ run: { state: 'refused', reason: 'confirmation_expired' } });
  assert.match(w.row(), /Not started: The confirmation expired\. Try again\./);
});

test('a status push redraws the row while the section is open, and an unchanged row is left alone', async () => {
  const w = await section();
  await w.setPaired({ run: { state: 'running', deleted: 5, remaining: 7 } });
  assert.match(w.row(), /Deleting: 5 deleted, 7 left/);
  const node = w.panel.querySelector('[data-empty-row="paired"]');
  await w.setPaired({ run: { state: 'running', deleted: 5, remaining: 7 } });
  assert.ok(w.panel.querySelector('[data-empty-row="paired"]') === node);
});

test('the card at the foot says how an Empty pendant run is going', async () => {
  const w = await section();
  await w.setPaired({ run: { state: 'running', deleted: 3, remaining: 9 } });
  assert.match(w.foot(), /Deleting: 3 deleted, 9 left by the last count\./);
});
