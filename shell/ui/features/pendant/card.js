// The pendant's card at the sidebar's foot (UI-1, UI-11): its name and connection, its
// battery, the recordings waiting on it, when a pull last finished, the transfer line
// (transfer.js), an Empty pendant run's line (empty.js), Check pendant, and a menu with Empty
// pendant, Rename and the pendant's settings. While the core is stopped it reads Unavailable and nothing
// in it can be pressed (W12); with no pendant paired it offers pairing.
import { emptyReason, emptyRunText, openEmpty } from './empty.js';
import { openRename } from './nickname.js';
import { openMenu } from './menu.js';
import { openPairSheet, pairingBusy, pairingNotice, pairingState, pairLabel } from './pairing.js';
import { createRedraw } from './redraw.js';
import { activity, canCheck, canReconnect, checkPendant, reconnectPendant } from './transfer.js';
import { isConnected, lastPull, pendantName, percent, presence, reading, waiting } from './words.js';

export function mountCard(host, pendant) {
  const { app, t } = pendant;
  // The foot is the quiet place: at rest it says nothing; the resting words are Check pendant's
  // title here, and Settings' Pendant section says them in full.
  const quiet = line => (!line.title && line.detail === t('checkHint') ? null : line);
  const { h } = app;
  const element = h('section', { class: 'pendant-card', dataset: { pendantCard: '' } });
  host.append(element);
  const redraw = createRedraw(element);

  function view() {
    const status = pendant.status();
    const device = status?.device ?? null;
    const stopped = pendant.stopped();
    const claimed = !!device?.claimed;
    const paired = claimed && !stopped;
    const locale = pendant.locale();
    const battery = reading(t, locale, paired ? device.battery : null, device?.battery_stale, device?.battery_updated_at, percent);
    return {
      language: pendant.language(), stopped, known: !!status, claimed, paired,
      name: claimed ? pendantName(t, device) : t('pendant'),
      presence: status || stopped ? presence(t, device, stopped) : t('unknown'),
      state: stopped ? 'unavailable' : !paired ? 'unpaired' : isConnected(device) ? 'connected' : 'away',
      battery,
      waiting: paired ? waiting(t, device.storage_files) : '',
      waitingStale: paired && !!device.storage_stale,
      pulled: paired ? lastPull(t, locale, status.empty?.paired?.last_import_at) : '',
      activity: paired ? quiet(activity(t, device, { checking: !!pendant.local.checking })) : null,
      emptying: paired ? emptyRunText(t, status.empty?.paired?.run, pendantName(t, device)) : '',
      check: canCheck(pendant),
      reconnect: canReconnect(pendant),
      pairing: pairingState(pendant), pairLabel: pairLabel(pendant), pairBusy: pairingBusy(pendant),
    };
  }

  function menu(anchor) {
    openMenu(app, {
      anchor, label: t('pendantActions'),
      items: [{ id: 'empty', label: t('emptyPendantMenu') }, { id: 'rename', label: t('renamePendantMenu') }, { id: 'settings', label: t('pendantSettings') }],
      onSelect: id => {
        if (id === 'settings') return app.router.navigate({ name: 'settings', section: 'pendant' });
        if (id === 'rename') return openRename(pendant);
        const row = pendant.status()?.empty?.paired;
        if (!row) return;
        if (row.reason) app.toast(t('emptyRefused', { reason: emptyReason(t, row.reason) }), { kind: 'error' });
        else openEmpty(pendant, 'paired', row.address);
      },
    });
  }

  function build(v) {
    const head = h('div', { class: 'pendant-head' },
      h('span', { class: 'pendant-dot', dataset: { presence: v.state }, 'aria-hidden': 'true' }),
      h('strong', { class: 'pendant-name' }, v.name),
      h('span', { class: 'pendant-presence', dataset: { pendantPresence: '' } }, v.presence));
    // With the core stopped nothing is known of a pairing: no offer to pair.
    if (!v.claimed && v.stopped) return [head];
    if (!v.claimed) {
      return [head, pairingNotice(pendant, { quiet: true }),
        h('button', { type: 'button', class: 'button pendant-pair', disabled: v.stopped || !v.known || v.pairBusy, dataset: { action: 'pair', focus: 'pair' }, on: { click: () => openPairSheet(pendant) } }, v.pairLabel)];
    }
    const battery = h('span', { class: v.battery.stale ? 'pendant-reading is-stale' : 'pendant-reading', title: v.battery.title || null, dataset: { reading: 'battery' } },
      t('batteryReading', { value: v.battery.text }));
    const line = v.activity ? h('p', { class: 'pendant-activity', role: 'status', dataset: v.activity.active ? { pendantActivity: '', active: '' } : { pendantActivity: '' } },
      v.activity.title ? h('strong', {}, v.activity.title) : null, v.activity.title ? ' ' : null, v.activity.detail) : null;
    return [head,
      h('p', { class: 'pendant-readings' }, battery,
        v.paired ? h('span', { class: v.waitingStale ? 'pendant-reading is-stale' : 'pendant-reading', dataset: { reading: 'waiting' } }, v.waiting) : null,
        v.paired ? h('span', { class: 'pendant-reading', dataset: { reading: 'pulled' } }, v.pulled) : null),
      line,
      v.emptying ? h('p', { class: 'pendant-activity', role: 'status', dataset: { emptyLine: '' } }, v.emptying) : null,
      pairingNotice(pendant, { quiet: true }),
      h('div', { class: 'pendant-actions' },
        h('button', { type: 'button', class: 'button', title: t('checkHint'), disabled: !v.check, dataset: { action: 'check', focus: 'check' }, on: { click: () => checkPendant(pendant) } }, t('checkPendant')),
        v.reconnect ? h('button', { type: 'button', class: 'button', title: t('reconnectHint'), dataset: { action: 'reconnect', focus: 'reconnect' }, on: { click: () => reconnectPendant(pendant) } }, t('reconnectPendant')) : null,
        h('button', { type: 'button', class: 'icon-button', 'aria-haspopup': 'menu', 'aria-label': t('pendantActions'), title: t('pendantActions'), disabled: !v.paired,
          dataset: { action: 'pendant-menu', focus: 'pendant-menu' }, on: { click: event => menu(event.currentTarget) } }, app.icon('more')))];
  }

  const draw = () => { const v = view(); redraw(JSON.stringify(v), () => build(v)); };
  const off = pendant.on(draw);
  draw();
  return { element, redraw: draw, unmount() { off(); element.remove(); } };
}
