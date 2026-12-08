// Settings' Pendant section (UI-11; L20 embeds it in Settings, UI-13), as 0.2.10's Settings >
// Device showed it: the switch to keep the pendant connected while idle (standby.js), then the
// paired device (app.js `deviceView(true)`): its name and connection, the
// readings, when it was last seen, the transfer line, Check pendant and Rename, and its details
// as the pendant reported them (the boot image is never reported: a custom image can carry the
// same firmware label), with Pair another device, and its Empty pendant row (empty.js), redrawn
// on its own; then Other devices (recognise.js). With none paired it explains and offers pairing. The details stay open across
// status pushes.
import { emptyRow } from './empty.js';
import { openRename } from './nickname.js';
import { openPairSheet, pairingBusy, pairingNotice, pairLabel } from './pairing.js';
import { mountRecognise } from './recognise.js';
import { mountStandby } from './standby.js';
import { mountPendantSwitcher } from './switcher.js';
import { createRedraw } from './redraw.js';
import { activity, canCheck, canReconnect, checkPendant, reconnectPendant } from './transfer.js';
import { lastPull, pendantName, percent, presence, reading, waiting, when } from './words.js';

const MIB = 1048576;

function clockWords(t, locale, clock) {
  if (!clock) return t('unknown');
  const state = !clock.verified ? t('clockFailed') : clock.updated ? t('clockUpdated') : t('clockAccurate');
  return `${when(t, locale, Number(clock.checked_at) * 1000)} · ${state}`;
}

function isLiveOnlyModel(device) {
  if (!device?.claimed) return false;
  const model = String(device.info?.model_number ?? '').toLowerCase();
  const fw = String(device.info?.firmware_revision ?? '').trim();
  const adv = String(device.advertised_name ?? '').toLowerCase();
  if (model === 'omi cv 1' && fw === '3.0.19') return false;
  return model.includes('devkit') || model.includes('openglass') || adv.includes('devkit') || adv.includes('openglass');
}

function details(pendant, device) {
  const { t } = pendant;
  const locale = pendant.locale();
  const info = device.info ?? {};
  return {
    identity: [
      [t('advertisedName'), device.advertised_name || t('unknown')],
      [t('deviceId'), device.id || t('unknown')],
      [t('firmwareVersion'), info.firmware_revision || t('unknown')],
      [t('hardwareVersion'), info.hardware_revision || t('unknown')],
      [t('bootImageVersion'), t('bootImageUnknown')],
    ],
    read: [
      info.checked_at ? [t('versionsRead'), when(t, locale, info.checked_at)] : null,
      [t('clockChecked'), clockWords(t, locale, device.clock)],
    ].filter(Boolean),
  };
}

export function mountSettingsPanel(host, pendant) {
  const { app, t } = pendant;
  const { h } = app;
  const element = h('div', { class: 'pendant-settings', dataset: { pendantSettings: '' } });
  host.append(element);
  const standby = mountStandby(element, pendant);
  const main = h('div', { class: 'pendant-panel-main' });
  const emptying = h('div', { class: 'pendant-panel-part' });
  element.append(h('section', { class: 'pendant-panel', 'aria-label': t('pendant') }, main, emptying));
  const redraw = createRedraw(main);
  const redrawEmpty = createRedraw(emptying);
  let open = false;

  function view() {
    const status = pendant.status();
    const device = status?.device ?? null;
    const stopped = pendant.stopped();
    const claimed = !!device?.claimed;
    const live = claimed && !stopped;
    const locale = pendant.locale();
    const storage = reading(t, locale, live ? device.storage_percent : null, device?.storage_stale, device?.storage_updated_at, percent);
    const used = Number.isFinite(device?.storage_bytes) && device.storage_bytes >= 0 ? (device.storage_bytes / MIB).toFixed(1) : null;
    return {
      language: pendant.language(), known: !!status, stopped, claimed, live, open,
      name: claimed ? pendantName(t, device) : t('pendant'), presence: presence(t, device, stopped),
      battery: reading(t, locale, live ? device.battery : null, device?.battery_stale, device?.battery_updated_at, percent),
      storage: { ...storage, title: used === null ? storage.title : `${storage.title || storage.text} · ${t('storageMiB', { used })}` },
      waiting: live ? waiting(t, device.storage_files) : '',
      seen: live ? (device.last_seen_at ? `${t('lastSeen')}: ${when(t, locale, device.last_seen_at)}` : t('lastSeenUnknown')) : '',
      pulled: live ? lastPull(t, locale, status.empty?.paired?.last_import_at) : '',
      activity: live ? activity(t, device, { checking: !!pendant.local.checking }) : null,
      liveOnly: live && isLiveOnlyModel(device),
      check: canCheck(pendant), reconnect: canReconnect(pendant), busy: pairingBusy(pendant), label: pairLabel(pendant),
      pairing: pendant.local.pairing ?? device?.pairing ?? null,
      details: claimed && open ? details(pendant, device) : null,
    };
  }

  const toggle = () => { open = !open; draw(); };
  const rows = list => h('dl', { class: 'pendant-rows' }, list.map(([name, value]) => h('div', { class: 'pendant-row' }, h('dt', {}, name), h('dd', {}, value))));

  function build(v) {
    const off = v.stopped || !v.known || v.busy;
    const head = h('header', { class: 'pendant-panel-head' },
      h('h3', { class: 'pendant-panel-title' }, v.name),
      h('span', { class: 'pendant-presence' }, v.presence));
    if (!v.claimed) {
      return [head, h('p', { class: 'pendant-hint' }, t('pairHint')), pairingNotice(pendant),
        h('div', { class: 'pendant-actions' },
          h('button', { type: 'button', class: 'button button-primary', disabled: off, dataset: { action: 'pair', focus: 'pair' }, on: { click: () => openPairSheet(pendant) } }, v.label))];
    }
    const value = (r, words) => h('span', { class: r.stale ? 'pendant-reading is-stale' : 'pendant-reading', title: r.title || null }, words);
    return [
      head,
      h('p', { class: 'pendant-readings' }, value(v.battery, t('batteryReading', { value: v.battery.text })), value(v.storage, t('storageReading', { value: v.storage.text })),
        v.waiting ? h('span', { class: 'pendant-reading' }, v.waiting) : null),
      v.live ? h('p', { class: 'pendant-hint' }, v.seen, ' · ', v.pulled) : null,
      v.liveOnly ? h('p', { class: 'pendant-hint', dataset: { liveOnlyNotice: '' } }, t('liveOnlyReady')) : null,
      v.activity ? h('p', { class: 'pendant-activity', role: 'status', dataset: { pendantActivity: 'settings' } }, v.activity.title ? [h('strong', {}, v.activity.title), ' '] : null, v.activity.detail) : null,
      pairingNotice(pendant, { quiet: true }),
      h('div', { class: 'pendant-actions' },
        h('button', { type: 'button', class: 'button', disabled: !v.check, dataset: { action: 'check', focus: 'check' }, on: { click: () => checkPendant(pendant) } }, t('checkPendant')),
        v.reconnect ? h('button', { type: 'button', class: 'button', title: t('reconnectHint'), dataset: { action: 'reconnect', focus: 'reconnect' }, on: { click: () => reconnectPendant(pendant) } }, t('reconnectPendant')) : null,
        h('button', { type: 'button', class: 'button', disabled: !v.live, dataset: { action: 'rename', focus: 'rename' }, on: { click: () => openRename(pendant) } }, t('renamePendant'))),
      h('button', { type: 'button', class: 'pendant-disclosure', 'aria-expanded': String(v.open), dataset: { action: 'details', focus: 'details' }, on: { click: toggle } }, t('pendantDetails')),
      v.details ? h('div', { class: 'pendant-details', dataset: { pendantDetails: '' } },
        rows(v.details.identity), h('p', { class: 'pendant-hint' }, t('deviceVersionHelp')), rows(v.details.read),
        h('button', { type: 'button', class: 'button', disabled: off, dataset: { action: 'pair-another', focus: 'pair-another' }, on: { click: () => openPairSheet(pendant) } }, t('pairAnother'))) : null,
    ];
  }

  function drawEmpty() {
    const row = pendant.stopped() ? null : pendant.status()?.empty?.paired ?? null;
    const v = { language: pendant.language(), stopped: pendant.stopped(), row };
    redrawEmpty(JSON.stringify(v), () => (row ? emptyRow(pendant, { route: 'paired', address: row.address, name: row.name || t('omi'), reason: row.reason, run: row.run }) : null));
  }

  const draw = () => { const v = view(); redraw(JSON.stringify(v), () => build(v)); drawEmpty(); };
  const off = pendant.on(draw);
  draw();
  const switcher = mountPendantSwitcher(element, pendant);
  const limitlessNote = h('section', { class: 'pendant-panel pendant-limitless-guide', dataset: { limitlessGuide: '' }, 'aria-label': t('limitlessTitle') },
    h('header', { class: 'pendant-panel-head' },
      h('h3', { class: 'pendant-panel-title' }, t('limitlessTitle'))),
    h('p', { class: 'pendant-hint' }, t('limitlessBody')),
    h('p', { class: 'pendant-hint' }, t('limitlessResetSteps')),
    h('p', { class: 'pendant-hint' }, t('limitlessHardwareNotice')));
  element.append(limitlessNote);
  const others = mountRecognise(element, pendant);
  return { unmount() { off(); standby.unmount(); switcher.unmount(); others.unmount(); element.remove(); } };
}
