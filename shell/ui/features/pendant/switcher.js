// Multi-pendant switcher (v1.1 Phase 2A): remembers multiple paired wearables so you can
// switch the active unit without wiping the other unit's pairing or nickname. Preserves
// Escuchito's single-active-capture invariant (switching is disabled while capturing/pairing).
import { createRedraw } from './redraw.js';
import { pairingBusy } from './pairing.js';

export function mountPendantSwitcher(host, pendant) {
  const { app, t } = pendant;
  const { h } = app;
  const section = h('section', { class: 'pendant-panel pendant-switcher', dataset: { pendantSwitcher: '' }, 'aria-label': t('pairedWearables') });
  host.append(section);
  const redraw = createRedraw(section);
  let pendants = [];
  let busyAction = false;
  let lastKey = '';

  async function refresh() {
    if (pendant.stopped()) return;
    try {
      const reply = await app.rpc.call('device.pendants.list');
      pendants = Array.isArray(reply?.pendants) ? reply.pendants : [];
    } catch {
      pendants = [];
    }
    draw();
  }

  async function switchTo(deviceId) {
    if (busyAction) return;
    busyAction = true;
    draw();
    try {
      const reply = await app.call('device.pendants.switch', { device_id: deviceId });
      if (Array.isArray(reply?.pendants)) pendants = reply.pendants;
      app.toast(t('switchedWearable'));
    } catch {
      // app.call already surfaces the refusal toast.
    } finally {
      busyAction = false;
      draw();
    }
  }

  async function forget(item) {
    if (busyAction) return;
    busyAction = true;
    draw();
    try {
      const reply = await app.call('device.pendants.forget', { device_id: item.address });
      if (Array.isArray(reply?.pendants)) pendants = reply.pendants;
      app.toast(t('forgotWearable', { name: item.display_name || item.name }));
    } catch {
      // app.call already surfaces the refusal toast.
    } finally {
      busyAction = false;
      draw();
    }
  }

  function build(v) {
    if (v.pendants.length < 2) return null;
    const disabled = v.stopped || v.busy || v.capturing;
    return [
      h('header', { class: 'pendant-panel-head' },
        h('h3', { class: 'pendant-panel-title' }, t('pairedWearables'))),
      h('p', { class: 'pendant-hint' }, t('pairedWearablesHelp')),
      h('ul', { class: 'pendant-candidates pendant-switcher-list' },
        v.pendants.map(item => h('li', { class: 'pendant-switcher-item', dataset: { address: item.address, active: String(!!item.active) } },
          h('strong', {}, item.display_name || item.name),
          h('span', { class: 'pendant-hint' }, item.active ? t('activeWearable') : (item.adapter_id || 'omi')),
          !item.active
            ? h('button', {
              type: 'button',
              class: 'button',
              disabled,
              dataset: { action: 'switch-wearable' },
              on: { click: () => switchTo(item.address) },
            }, t('switchWearable'))
            : null,
          h('button', {
            type: 'button',
            class: 'button',
            disabled,
            dataset: { action: 'forget-wearable' },
            on: { click: () => forget(item) },
          }, t('forgetWearable'))))),
    ];
  }

  function draw() {
    const status = pendant.status();
    const state = status?.state ?? 'idle';
    const v = {
      language: pendant.language(),
      stopped: pendant.stopped(),
      busy: busyAction || pairingBusy(pendant),
      capturing: state === 'recording' || state === 'paused',
      pendants,
    };
    const key = JSON.stringify(v);
    section.hidden = pendants.length < 2;
    redraw(key, () => build(v));
  }

  const off = pendant.on(() => {
    const dev = pendant.device();
    const statusKey = `${dev?.id ?? ''}:${dev?.name ?? ''}:${dev?.claimed ?? false}:${pendant.stopped()}`;
    if (statusKey !== lastKey) {
      lastKey = statusKey;
      refresh();
    } else {
      draw();
    }
  });
  refresh();
  return { unmount() { off(); section.remove(); }, refresh };
}
