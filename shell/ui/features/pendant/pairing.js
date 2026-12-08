// Pairing (UI-11, warning row W22), as 0.2.10 paired (app.js `beginPairing`, `pairingText`,
// the pair-confirm modal): a sheet says how pairing works (and, while a pendant is paired, that
// the new one replaces it and is emptied), then `device.claim` starts the core's claim. The
// core reports each phase in the `claim_progress` push and in `status.device.pairing`
// (app_service.py `_pairing_progress`): scanning, connecting, confirming (tap once within 30
// seconds), not_confirmed, then paired or failed with a reason (claim.py `not_found`,
// `not_confirmed`; app_service.py `connection_failed`). A claim the core refuses before any
// Bluetooth work (consent, a recording in progress, W33) is the shell's error toast.

const ACTIVE = new Set(['scanning', 'connecting', 'confirming', 'confirming_ui', 'not_confirmed']);

// The pairing state to show: the newest `claim_progress` heard since the last status, else
// the status's own.
export function pairingState(pendant) {
  return pendant.local.pairing ?? pendant.device()?.pairing ?? { phase: 'idle' };
}

export const pairingBusy = pendant => !!pendant.local.claiming || ACTIVE.has(pairingState(pendant).phase);

export function pairingLine(t, pairing = {}) {
  switch (pairing.phase) {
    case 'scanning': return t('pairScanning');
    case 'connecting': return t('pairConnecting');
    case 'confirming': return t('pairConfirming');
    case 'confirming_ui': {
      const base = pairing.candidate_name || 'Wearable';
      const id = pairing.candidate_short_id || (typeof pairing.candidate_address === 'string' ? pairing.candidate_address.slice(-6) : '');
      return t('pairConfirmingUi', { name: id ? `${base} (${id})` : base });
    }
    case 'not_confirmed': return t('pairNotConfirmed');
    case 'paired': return t('paired');
    case 'failed':
      if (pairing.reason === 'not_found') return t('pairNotFound');
      if (pairing.reason === 'not_confirmed') return t('pairNotConfirmed');
      if (pairing.reason === 'connection_failed') return t('pairConnectionFailed');
      return t('pairFailed');
    default: return '';
  }
}

// The line under a pair button, with the tap hint while the core waits for the tap. `quiet`
// leaves out the lasting "Paired" (the card shows the pendant itself instead).
export function pairingNotice(pendant, { quiet = false } = {}) {
  const { app, app: { h }, t } = pendant;
  const pairing = pairingState(pendant);
  const words = pairingLine(t, pairing);
  if (!words || (quiet && pairing.phase === 'paired')) return null;
  const token = typeof pairing.confirm_token === 'string' ? pairing.confirm_token : null;
  const uiConfirm = pairing.phase === 'confirming_ui'
    ? h('span', { class: 'pendant-actions' },
      h('button', { type: 'button', class: 'button button-primary', dataset: { action: 'confirm-ui-device' }, on: { click: () => app.call('device.claim.confirm', { confirm: true, token }).catch(() => {}) } }, t('confirmLiveOnlyDevice')),
      h('button', { type: 'button', class: 'button', dataset: { action: 'skip-ui-device' }, on: { click: () => app.call('device.claim.confirm', { confirm: false, token }).catch(() => {}) } }, t('skipDevice')))
    : null;
  return h('p', { class: 'pendant-pairing', role: 'status', dataset: { pairingLine: pairing.phase } },
    h('strong', {}, words),
    pairing.phase === 'confirming' ? h('span', { class: 'pendant-hint' }, t('pairConfirmHint')) : null,
    pairing.phase === 'confirming_ui' ? h('span', { class: 'pendant-hint' }, t('pairConfirmUiHint')) : null,
    uiConfirm);
}

export function pairLabel(pendant) {
  const { t } = pendant;
  if (pairingBusy(pendant)) return t('pairing');
  return pairingState(pendant).phase === 'failed' ? t('tryAgain') : t('pairYourOmi');
}

// The core's claim. While the call runs a second press does nothing.
export async function startClaim(pendant) {
  if (pairingBusy(pendant) || pendant.stopped()) return;
  pendant.set({ claiming: true });
  pendant.guess({ pairing: { phase: 'scanning' } });
  try {
    await pendant.app.call('device.claim', {});
  } catch {
    pendant.local.pairing = null;
  } finally {
    pendant.set({ claiming: false });
  }
}

// The confirm sheet: what pairing does, and when a pendant is paired, what replacing it means.
export function openPairSheet(pendant) {
  const { app, t } = pendant;
  if (pairingBusy(pendant)) return;
  const device = pendant.device();
  const replacing = !!device?.claimed;
  const current = device?.name || device?.advertised_name || t('omi');
  app.sheet({
    title: replacing ? t('pairReplaceTitle') : t('pairYourOmi'),
    body: ({ h }) => [
      h('p', {}, t('pairConfirmBody')),
      replacing ? [h('p', { class: 'pendant-warning' }, h('strong', {}, t('pairReplaceWarning', { name: current }))),
        h('p', { class: 'pendant-hint' }, t('pairReplaceHint')),
        h('p', { class: 'pendant-hint' }, t('pairSwitchSavedHint', { name: current })),
        h('p', { class: 'pendant-hint' }, t('pairReplaceRecognise', { name: current }))] : null,
      h('p', { class: 'pendant-instructions' }, t('pairConfirmInstructions')),
    ],
    actions: [{ id: 'cancel', label: t('cancel') }, { id: 'confirm-pair', label: replacing ? t('pairReplaceConfirm') : t('pairYourOmi'), kind: 'primary' }],
    onAction: id => { if (id === 'confirm-pair') startClaim(pendant); },
  });
}

// A claim's phase heard between two statuses shows until the next one.
export function watchPairing(pendant) {
  pendant.app.on('claim_progress', progress => { if (progress?.phase) pendant.guess({ pairing: progress }); });
}
