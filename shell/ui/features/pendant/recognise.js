// Other devices (UI-11, warning row W31): a second pendant recognised, as 0.2.10 did it
// (app.js `recognisedView`, `recogniseAction`; ruling D48). A recognised pendant is
// checked read-only and never collected from or claimed: the paired pendant stays the one
// Escuchito records and imports from. The core reports `status.recognition` (scanning,
// choose with candidates, checking, recognised, failed with a reason and the core's message)
// and `status.recognised_devices`, each with its last check; `device.recognise.scan`,
// `.check`, `.forget` and `.dismiss` act. Each recognised pendant has its own Empty pendant row.
// The region redraws on its own, so a change elsewhere in the status leaves it as it is. With
// no pendant paired it shows nothing, as 0.2.10 showed it only beside a paired device.
import { emptyRow, recognisedRun } from './empty.js';
import { pairingBusy } from './pairing.js';
import { createRedraw } from './redraw.js';
import { when } from './words.js';

const BUSY = new Set(['scanning', 'checking']);
const CLOSABLE = new Set(['choose', 'failed', 'recognised']);

function phaseLine(t, recognition) {
  switch (recognition.phase) {
    case 'scanning': return t('recogniseScanning');
    case 'choose': return t('recogniseChoose');
    case 'checking': return t('recogniseChecking');
    case 'recognised': return t('recogniseDone');
    case 'failed': return recognition.reason === 'not_found' ? t('recogniseNotFound') : t('recogniseFailed', { message: recognition.message || '' });
    default: return '';
  }
}

export function mountRecognise(host, pendant) {
  const { app, t } = pendant;
  const { h } = app;
  const element = h('section', { class: 'pendant-panel', dataset: { recognise: '' } });
  host.append(element);
  const redraw = createRedraw(element);
  const servicesOpen = new Set();

  function act(method, params, guess) {
    if (guess) pendant.guess({ recognition: guess });
    app.call(method, params).catch(() => {});
  }

  function view() {
    const status = pendant.status();
    const recognition = pendant.local.recognition ?? status?.recognition ?? { phase: 'idle' };
    const empty = pendant.local.emptySession ? { ...status?.empty, session: pendant.local.emptySession } : status?.empty;
    const devices = (status?.recognised_devices ?? []).map(device => ({
      device, open: servicesOpen.has(device.address),
      empty: { reason: empty?.recognised?.[device.address]?.reason ?? null, run: recognisedRun(empty, device.address) },
    }));
    return {
      language: pendant.language(), locale: pendant.locale(), recognition, devices, stopped: pendant.stopped(), claimed: !!status?.device?.claimed,
      off: BUSY.has(recognition.phase) || pairingBusy(pendant) || pendant.stopped() || !status,
    };
  }

  function deviceRow(v, { device, open, empty }) {
    const check = device.check ?? {};
    const services = check.services ?? [];
    const rows = [['deviceId', device.address], ['firmwareVersion', check.firmware_revision], ['modelNumber', check.model_number],
      ['hardwareVersion', check.hardware_revision], ['manufacturer', check.manufacturer], ['codec', check.codec_name],
      ['battery', typeof check.battery === 'number' ? `${Math.round(check.battery)}%` : null],
      ['lastChecked', check.checked_at ? when(t, v.locale, check.checked_at) : null]];
    const label = { deviceId: t('deviceId'), firmwareVersion: t('firmwareVersion'), modelNumber: t('modelNumber'), hardwareVersion: t('hardwareVersion'),
      manufacturer: t('manufacturer'), codec: t('codec'), battery: t('battery'), lastChecked: t('lastChecked') };
    const toggle = () => { if (open) servicesOpen.delete(device.address); else servicesOpen.add(device.address); draw(); };
    return h('div', { class: 'pendant-recognised', dataset: { address: device.address } },
      h('h4', { class: 'pendant-panel-title' }, device.name || t('omi')),
      h('p', { class: 'pendant-hint' }, t('recognisedNotCollecting')),
      h('dl', { class: 'pendant-rows' }, rows.map(([key, value]) => h('div', { class: 'pendant-row' }, h('dt', {}, label[key]), h('dd', {}, value ?? t('unknown'))))),
      h('button', { type: 'button', class: 'pendant-disclosure', 'aria-expanded': String(open), dataset: { action: 'services', focus: `services-${device.address}` }, on: { click: toggle } },
        t('gattServices', { count: services.length })),
      open ? h('ul', { class: 'pendant-services' }, services.map(uuid => h('li', {}, h('code', {}, uuid)))) : null,
      device.last_error ? h('p', { class: 'pendant-warning', role: 'status' }, t('lastCheckFailed', { message: device.last_error.message || '' })) : null,
      h('div', { class: 'pendant-actions' },
        h('button', { type: 'button', class: 'button', disabled: v.off, dataset: { action: 'recognise-check', address: device.address, focus: `check-${device.address}` },
          on: { click: () => act('device.recognise.check', { address: device.address }, { phase: 'checking', address: device.address }) } }, t('recogniseCheckAgain')),
        h('button', { type: 'button', class: 'button', disabled: v.off, dataset: { action: 'recognise-forget', address: device.address, focus: `forget-${device.address}` },
          on: { click: () => act('device.recognise.forget', { address: device.address }) } }, t('recogniseForget'))),
      emptyRow(pendant, { route: 'recognised', address: device.address, name: device.name || t('omi'), ...empty }));
  }

  function build(v) {
    if (!v.claimed) return [];
    const line = phaseLine(t, v.recognition);
    const candidates = v.recognition.phase === 'choose' ? h('ul', { class: 'pendant-candidates' }, (v.recognition.candidates ?? []).map(candidate =>
      h('li', {},
        h('span', {}, `${candidate.name || t('omi')} `, h('code', {}, candidate.address), ` · ${t('signal')}: ${typeof candidate.rssi === 'number' ? `${candidate.rssi} dBm` : t('unknown')}`),
        h('button', { type: 'button', class: 'pendant-link', dataset: { action: 'recognise-check', address: candidate.address, focus: `candidate-${candidate.address}` },
          on: { click: () => act('device.recognise.check', { address: candidate.address }, { phase: 'checking', address: candidate.address }) } }, t('recogniseCheckThis'))))) : null;
    return [
      h('header', { class: 'pendant-panel-head' }, h('h3', { class: 'pendant-panel-title' }, t('otherDevices'))),
      h('p', { class: 'pendant-hint' }, t('recognisedHint')),
      v.devices.map(one => deviceRow(v, one)),
      line ? h('p', { class: 'pendant-activity', role: 'status' }, line) : null,
      candidates,
      h('div', { class: 'pendant-actions' },
        h('button', { type: 'button', class: 'button', disabled: v.off, dataset: { action: 'recognise-scan', focus: 'recognise-scan' }, on: { click: () => act('device.recognise.scan', {}, { phase: 'scanning' }) } }, t('recogniseSecond')),
        CLOSABLE.has(v.recognition.phase) ? h('button', { type: 'button', class: 'pendant-link', dataset: { action: 'recognise-dismiss', focus: 'recognise-dismiss' },
          on: { click: () => act('device.recognise.dismiss', {}) } }, t('close')) : null),
    ];
  }

  const draw = () => { const v = view(); redraw(JSON.stringify(v), () => build(v)); };
  const off = pendant.on(draw);
  draw();
  return { unmount() { off(); element.remove(); } };
}
