// Check pendant and the pendant's transfer line (UI-11; warning rows W23 to W27): sync_now
// asked once at a time, and what the core's `device.sync` says, in words, on the card.
// Carried from device-check.test.mjs ("Device-check dispatch, duplicate guard, failure, stale
// state and scroll preservation"; "Queue transfer, closure, stale ... states": the device's
// rows) and two-device.test.mjs ("Import refusals are named in the sync status and the
// queue, each by its own cause, and go quiet when stale"). In 1.0.0 the device's queue rows
// and its sync line are one line on the pendant's card: the queue panel is gone (UI-1).
import test from 'node:test';
import assert from 'node:assert/strict';
import { startPendant, text } from '../../testing/pendant-window.js';
import en from '../../i18n/pendant.en.js';
import es from '../../i18n/pendant.es.js';

const line = w => text(w.find('[data-pendant-activity]'));
const sync = value => ({ device: { sync: value } });

function syncNow(result = 'ok') {
  const sent = [];
  return {
    sent,
    answers: {
      command: (params, { push }) => {
        sent.push(params);
        const id = 7;
        setImmediate(() => push('command_result', { id, done_at: '2026-11-20 15:40:02', result }));
        return { command_id: id };
      },
      'command.result': ({ id }) => ({ id, done_at: null, result: null }),
    },
  };
}

test('Check pendant asks the core for sync_now once, however often it is pressed', async () => {
  const commands = syncNow();
  const w = await startPendant({ state: sync({ state: 'idle', files_deferred: 1, stale: false }), answers: commands.answers });
  assert.match(line(w), /Waiting for the pendant to close its recording/);
  const recent = w.find('[data-slot="recent"]');
  recent.scrollTop = 240;
  const check = w.find('[data-action="check"]');
  check.click();
  check.click();
  assert.match(line(w), /Requesting a pendant check/);
  await w.settle();
  assert.deepEqual(commands.sent, [{ kind: 'sync_now', payload: null }]);
  assert.equal(w.find('[data-action="check"]').disabled, false, 'free again once done');
  assert.equal(recent.scrollTop, 240, 'only the pendant\'s card is redrawn');
});

test('a failed check frees the button and shows the core\'s words', async () => {
  const commands = syncNow('error: no runtime');
  const w = await startPendant({ answers: commands.answers });
  await w.press('check');
  assert.equal(w.find('[data-action="check"]').disabled, false);
  assert.doesNotMatch(line(w), /Requesting/);
  assert.match(text(w.find('.toast-error')), /no runtime/);
});

test('Check pendant is offered only while the pendant is connected and no transfer runs', async () => {
  const w = await startPendant();
  const check = () => w.find('[data-action="check"]').disabled;
  assert.equal(check(), false);
  for (const placed of [{ device: { presence: 'away' } }, sync({ state: 'syncing', stale: false })]) {
    await w.core.pendant.set({ device: { presence: 'connected', sync: null } });
    await w.core.pendant.set(placed);
    await w.settle();
    assert.equal(check(), true, JSON.stringify(placed));
  }
  await w.core.pendant.set({ device: { pairing: { phase: 'scanning' }, sync: null } });
  await w.settle();
  assert.equal(check(), true, 'not while pairing');
});

test('a sync status that is stale says nothing about now: the resting words, or that a transfer waits', async () => {
  const w = await startPendant({ state: sync({ state: 'idle', stale: true }) });
  const panel = w.mount('mountPendantSettings');
  const resting = () => text(panel.querySelector('[data-pendant-activity]'));
  assert.match(resting(), /Imports run automatically while connected/);
  assert.ok(!w.find('[data-slot="pendant"] [data-pendant-activity]'), 'the foot stays quiet at rest');
  assert.match(w.find('[data-action="check"]').getAttribute('title'), /Imports run automatically/);
  await w.core.pendant.set(sync(null));
  await w.settle();
  assert.match(resting(), /Imports run automatically/);
  // 0.2.10 said both here, the resting line in the device panel and this row in the queue.
  await w.core.pendant.set(sync({ state: 'idle', stale: true, files_deferred: 1 }));
  await w.settle();
  assert.match(line(w), /Pendant transfer pending/);
  assert.doesNotMatch(line(w), /Waiting for recording to finish/);
});

test('each transfer state reads as 0.2.10\'s line and queue row did', async () => {
  const w = await startPendant();
  const cases = [
    [{ state: 'syncing', stale: false, waiting_files: 1, bytes_received: 2097152 }, [/Importing from the pendant/, /2\.00 MB received in this transfer/, /Waiting for recording to finish/]],
    [{ state: 'syncing', stale: false, bytes_received: 0 }, [/Checking the pendant's recordings/, /Looking for saved audio on the pendant/]],
    [{ state: 'syncing', stale: true, waiting_files: 1, bytes_received: 2097152 }, [/Pendant transfer pending/, /Waiting for a fresh update from the pendant/]],
    [{ state: 'idle', stale: false, waiting_files: 1 }, [/Waiting for recording to finish/]],
    [{ state: 'preparing', stale: false }, [/Preparing pendant storage/, /getting ready\. Retrying automatically/]],
    [{ state: 'error', stale: false }, [/Pendant check failed/, /Use Check pendant to retry/]],
    [{ state: 'idle', stale: false, files_imported: 3 }, [/Imported 3 recordings for processing/]],
    [{ state: 'idle', stale: false, files_imported: 1 }, [/Imported 1 recording for processing/]],
    [{ state: 'idle', stale: false }, [/Checked\. No new completed recordings to import/]],
  ];
  for (const [value, words] of cases) {
    await w.core.pendant.set(sync(value));
    await w.settle();
    for (const pattern of words) assert.match(line(w), pattern, JSON.stringify(value));
  }
  await w.core.pendant.set(sync({ state: 'syncing', stale: true, bytes_received: 2097152 }));
  await w.settle();
  assert.doesNotMatch(line(w), /MB received/, 'a stale transfer shows no bytes');
  assert.equal(w.find('[data-pendant-activity]').dataset.active, undefined);
});

test('an import refusal is named by its own cause, and goes quiet when stale (W23)', async () => {
  const refusals = {
    firmware_refused: [/Import refused/, /does not run the supported firmware/, /Importación rechazada/, /no usa el firmware compatible/],
    identity_unread: [/Import paused/, /could not read this device's firmware/, /Importación en pausa/, /no pudo leer el firmware de este dispositivo/],
    list_shape_refused: [/Import refused/, /recording list came back in a form Escuchito does not accept/, /Importación rechazada/, /lista de grabaciones de este dispositivo llegó en una forma que Escuchito no acepta/],
  };
  for (const language of ['en', 'es']) {
    const w = await startPendant({ core: { settings: { language } } });
    for (const [error, [english, englishCause, spanish, spanishCause]] of Object.entries(refusals)) {
      await w.core.pendant.set(sync({ state: 'unsupported', error, stale: false }));
      await w.settle();
      const shown = line(w);
      for (const pattern of language === 'en' ? [english, englishCause] : [spanish, spanishCause]) assert.match(shown, pattern, `${language} ${error}`);
      assert.doesNotMatch(shown, /check failed|Use Check pendant|falló la revisión/i, `${language} ${error}`);
      for (const [other, words] of Object.entries(refusals)) {
        if (other !== error) assert.doesNotMatch(shown, language === 'en' ? words[1] : words[3], `${language} ${error} is not ${other}`);
      }
      await w.core.pendant.set(sync({ state: 'unsupported', error, stale: true }));
      await w.settle();
      assert.doesNotMatch(line(w), language === 'en' ? english : spanish, `${language} ${error} stale`);
    }
  }
  assert.match(en.identityUnread, /tries again when the device reconnects/);
  assert.match(es.identityUnread, /cuando el dispositivo se vuelva a conectar/);
  assert.match(en.listShapeRefused, /will not delete from it/);
  assert.match(es.listShapeRefused, /no borrará nada de él/);
});

test('the older refusal, a two-byte typed answer, keeps the plain check-failed words', async () => {
  const w = await startPendant({ state: sync({ state: 'unsupported', error: 'unsupported', stale: false }) });
  assert.match(line(w), /Pendant check failed/);
});

test('Check pendant and the line speak Spanish', async () => {
  const w = await startPendant({ core: { settings: { language: 'es' } }, state: sync({ state: 'preparing', stale: false }) });
  assert.equal(text(w.find('[data-action="check"]')), 'Revisar colgante');
  assert.match(line(w), /Preparando el almacenamiento del colgante/);
});

test('Reconnect appears only while the pendant is away and sends wake_reconnect once', async () => {
  const commands = syncNow();
  const w = await startPendant({ state: { device: { presence: 'out_of_range' } }, answers: commands.answers });
  const panel = w.mount('mountPendantSettings');
  assert.equal(w.find('[data-action="check"]').disabled, true);
  const btn = w.find('[data-pendant-card] [data-action="reconnect"]');
  assert.equal(text(btn), 'Reconnect');
  assert.equal(text(panel.querySelector('[data-action="reconnect"]')), 'Reconnect');
  btn.click();
  btn.click();
  await w.settle();
  assert.deepEqual(commands.sent, [{ kind: 'sync_now', payload: { wake_reconnect: true } }]);

  await w.core.pendant.set({ device: { presence: 'connecting' } });
  await w.settle();
  assert.equal(w.find('[data-pendant-card] [data-action="reconnect"]'), null);

  await w.core.pendant.set({ device: { presence: 'standby' } });
  await w.settle();
  assert.equal(w.find('[data-pendant-card] [data-action="reconnect"]'), null);
});

test('Reconnect speaks Spanish when away', async () => {
  const w = await startPendant({ core: { settings: { language: 'es' } }, state: { device: { presence: 'away' } } });
  assert.equal(text(w.find('[data-pendant-card] [data-action="reconnect"]')), 'Reconectar');
});
