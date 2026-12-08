// First-run setup's pairing step (L22 embeds it, UI-12): what pairing does, a button that
// pairs at once (the step is the confirmation), the pairing line, and the pendant once paired.
// With a pendant already paired it offers Pair another device, through the confirm sheet that
// says the new one replaces it.
import { openPairSheet, pairingBusy, pairingNotice, pairLabel, startClaim } from './pairing.js';
import { createRedraw } from './redraw.js';
import { pendantName } from './words.js';

export function mountStep(host, pendant) {
  const { app, t } = pendant;
  const { h } = app;
  const element = h('div', { class: 'pendant-step', dataset: { pendantStep: '' } });
  host.append(element);
  const redraw = createRedraw(element);

  function view() {
    const device = pendant.device();
    return {
      language: pendant.language(), off: pendant.stopped() || !pendant.status() || pairingBusy(pendant),
      claimed: !!device?.claimed, name: device?.claimed ? pendantName(t, device) : '',
      pairing: pendant.local.pairing ?? device?.pairing ?? null, label: pairLabel(pendant),
    };
  }

  function build(v) {
    return [
      h('p', {}, t('pairConfirmBody')),
      h('p', { class: 'pendant-instructions' }, t('pairConfirmInstructions')),
      v.claimed ? h('p', { class: 'pendant-paired' }, t('pairedWith', { name: v.name })) : null,
      pairingNotice(pendant, { quiet: v.claimed }),
      h('div', { class: 'pendant-actions' }, v.claimed
        ? h('button', { type: 'button', class: 'button', disabled: v.off, dataset: { action: 'pair-another', focus: 'pair-another' }, on: { click: () => openPairSheet(pendant) } }, t('pairAnother'))
        : h('button', { type: 'button', class: 'button button-primary', disabled: v.off, dataset: { action: 'pair-now', focus: 'pair-now' }, on: { click: () => startClaim(pendant) } }, v.label)),
    ];
  }

  const draw = () => { const v = view(); redraw(JSON.stringify(v), () => build(v)); };
  const off = pendant.on(draw);
  draw();
  return { unmount() { off(); element.remove(); } };
}
