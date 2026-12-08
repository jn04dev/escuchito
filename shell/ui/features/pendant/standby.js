// "Keep the pendant connected while idle": the setting `standby_enabled`, 0.2.10's switch at the
// head of Settings > Device (app.js:776, saved by `queueSetting`), at the head of Settings'
// Pendant section (coordinator ruling, 2026-11-24). A change is saved at once (UI-13) with
// what is happening beside it: saving, saved, or why not. One write is out at a time and the
// newest change follows it, so the core ends on the last change. A failed write keeps the
// change, for Retry or to be discarded; the core refuses it while a recording or a
// transcription is running.
import { createRedraw } from './redraw.js';

export function mountStandby(host, pendant) {
  const { app, t } = pendant;
  const { h } = app;
  const save = pendant.local.standby ??= { wanted: undefined, state: 'idle', error: '', busy: false };
  const element = h('section', { class: 'pendant-panel pendant-standby' });
  host.append(element);
  const redraw = createRedraw(element);

  async function flush() {
    if (save.busy) return;
    save.busy = true;
    while (save.wanted !== undefined) {
      const value = save.wanted;
      pendant.set({ standby: Object.assign(save, { state: 'saving', error: '' }) });
      try {
        await app.rpc.call('settings.set', { values: { standby_enabled: value } });
        if (save.wanted === value) Object.assign(save, { wanted: undefined, state: 'saved' });
      } catch (problem) {
        Object.assign(save, { state: 'failed', error: problem.message });
        break;
      }
    }
    save.busy = false;
    pendant.changed();
  }

  function change(event) {
    save.wanted = !!event.currentTarget.checked;
    pendant.changed();
    flush();
  }

  function view() {
    const settings = pendant.status()?.settings;
    return {
      language: pendant.language(), off: !settings || pendant.stopped(),
      checked: save.wanted ?? !!settings?.standby_enabled, state: save.state, error: save.error,
    };
  }

  function build(v) {
    const input = h('input', { type: 'checkbox', id: 'pendant-standby', 'aria-describedby': 'pendant-standby-help', disabled: v.off,
      dataset: { setting: 'standby_enabled', focus: 'standby' }, on: { change } });
    input.checked = v.checked;
    const words = { saving: t('saving'), saved: t('saved'), failed: t('saveFailed', { error: v.error }) }[v.state] ?? '';
    return [
      h('label', { class: 'pendant-switch', for: 'pendant-standby' }, input, t('standby')),
      h('p', { class: 'pendant-hint', id: 'pendant-standby-help' }, t('standbyHelp')),
      h('p', { class: v.state === 'failed' ? 'pendant-save is-failed' : 'pendant-save', role: 'status', dataset: { standbyStatus: v.state } }, words),
      v.state === 'failed' ? h('div', { class: 'pendant-actions' },
        h('button', { type: 'button', class: 'button', dataset: { action: 'retry-standby', focus: 'retry-standby' }, on: { click: flush } }, t('retry')),
        h('button', { type: 'button', class: 'pendant-link', dataset: { action: 'dismiss-standby', focus: 'dismiss-standby' },
          on: { click: () => { Object.assign(save, { wanted: undefined, state: 'idle', error: '' }); pendant.changed(); } } }, t('discardChange'))) : null,
    ];
  }

  const draw = () => { const v = view(); redraw(JSON.stringify(v), () => build(v)); };
  const off = pendant.on(draw);
  draw();
  return { unmount() { off(); element.remove(); } };
}
