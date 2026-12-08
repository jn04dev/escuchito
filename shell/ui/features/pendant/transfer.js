// The pendant's transfers: Check pendant (the `sync_now` command, one at a time) and the line
// that says what the core's `device.sync` reports (orchestrator.py `_publish_status`, from
// meta `device.sync_status`; `stale` when it is older than a minute or the pendant is not
// connected, app_service.py `_stale_metric`). 0.2.10 said it twice, as the device panel's line
// (app.js `deviceSyncText`) and as a row of the queue panel (`queueView`); 1.0.0 has no queue
// panel (UI-1), so the card shows one line: the queue row where 0.2.10 had one, with its
// detail, else the device line. Warning rows W23 (import refused), W24 (preparing), W25 (check
// failed), W26 (file still open) and W27 (transfer pending).
import { PendingCommand, SHELL_REPORTS, succeeded } from './commands.js';
import { isConnected } from './words.js';

const MB = 1048576;

// The firmware gate, an identity not read and the LIST shape check each end imports for the
// connection, each in its own words.
function refusal(t, sync) {
  if (sync?.error === 'firmware_refused') return t('firmwareRefused');
  if (sync?.error === 'identity_unread') return t('identityUnread');
  if (sync?.error === 'list_shape_refused') return t('listShapeRefused');
  return '';
}

// The device line of 0.2.10, for a state with no queue row.
function deviceLine(t, sync, checking) {
  if (checking) return t('checkRequested');
  if (!sync || sync.stale) return t('checkHint');
  if (sync.state === 'syncing') return t('checking');
  if (sync.state === 'preparing') return t('preparing');
  if (refusal(t, sync)) return refusal(t, sync);
  if (sync.state === 'error' || sync.state === 'unsupported') return t('checkFailed');
  if (sync.files_deferred > 0) return t('fileOpen');
  if (sync.files_imported > 0) return sync.files_imported === 1 ? t('importedOne') : t('importedMany', { count: sync.files_imported });
  return t('checked');
}

// `{ title, detail, active }`: what the card's line says. `active` marks a transfer under way.
export function activity(t, device, { checking = false } = {}) {
  const sync = device?.sync;
  if (checking || !device?.claimed || !sync) return { title: '', detail: deviceLine(t, sync, checking), active: false };
  const pending = sync.state === 'syncing' || sync.state === 'preparing' || sync.waiting_files > 0 || sync.files_deferred > 0;
  if (sync.stale) {
    return pending ? { title: t('transferPending'), detail: t('statusUnavailable'), active: false } : { title: '', detail: t('checkHint'), active: false };
  }
  if (sync.state === 'syncing') {
    const bytes = Number(sync.bytes_received);
    if (!(bytes > 0)) return { title: t('checkingRecordings'), detail: t('checkingDetail'), active: true };
    const received = t('received', { size: (bytes / MB).toFixed(2) });
    return { title: t('importing'), detail: sync.waiting_files > 0 ? `${received} ${t('closing')}.` : received, active: true };
  }
  if (sync.waiting_files > 0 || sync.files_deferred > 0) return { title: t('closing'), detail: t('fileOpen'), active: false };
  if (sync.state === 'preparing') return { title: t('preparingTitle'), detail: t('preparing'), active: false };
  if (refusal(t, sync)) return { title: '', detail: refusal(t, sync), active: false };
  if (sync.state === 'error' || sync.state === 'unsupported') return { title: t('checkFailed'), detail: t('checkAgain'), active: false };
  return { title: '', detail: deviceLine(t, sync, false), active: false };
}

const PAIRING = new Set(['scanning', 'connecting', 'confirming', 'not_confirmed']);
const AWAY = new Set(['away', 'out_of_range', 'disconnected']);
export const pairingActive = device => PAIRING.has(device?.pairing?.phase);

// Whether Check pendant can be pressed now, as 0.2.10 allowed it.
export function canCheck(pendant) {
  const device = pendant.device();
  const sync = device?.sync;
  return !!device?.claimed && !pendant.stopped() && !pendant.local.checking && isConnected(device)
    && !pendant.local.claiming && !pairingActive(device) && !(sync?.state === 'syncing' && !sync.stale);
}

// Manual reconnect when the paired pendant is away (wakes standby backoff).
export function canReconnect(pendant) {
  const device = pendant.device();
  return !!device?.claimed && !pendant.stopped() && !pendant.local.reconnecting
    && AWAY.has(String(device?.presence ?? '')) && !pendant.local.claiming && !pairingActive(device);
}

// Check pendant: sync_now, followed to its end. A failed result the shell already shows; a
// result it does not show, or a check still pending after 30 seconds, is said here.
export async function checkPendant(pendant) {
  const { app, t } = pendant;
  if (pendant.local.checking) return;
  pendant.set({ checking: true });
  try {
    const row = await pendant.commands.run('sync_now');
    if (!succeeded(row) && !SHELL_REPORTS.test(String(row.result ?? ''))) app.toast(t('commandNotDone', { result: String(row.result ?? '') }), { kind: 'error' });
  } catch (problem) {
    if (problem instanceof PendingCommand) app.toast(t('checkTimeout'), { kind: 'error' });
  } finally {
    pendant.set({ checking: false });
  }
}

export async function reconnectPendant(pendant) {
  const { app, t } = pendant;
  if (pendant.local.reconnecting) return;
  pendant.set({ reconnecting: true });
  try {
    const row = await pendant.commands.run('sync_now', { wake_reconnect: true });
    if (!succeeded(row) && !SHELL_REPORTS.test(String(row.result ?? ''))) app.toast(t('commandNotDone', { result: String(row.result ?? '') }), { kind: 'error' });
  } catch (problem) {
    if (problem instanceof PendingCommand) app.toast(t('checkTimeout'), { kind: 'error' });
  } finally {
    pendant.set({ reconnecting: false });
  }
}
