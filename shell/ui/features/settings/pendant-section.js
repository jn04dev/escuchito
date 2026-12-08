// Pendant (UI-13): the section embeds the controls L21 exports and builds none of its own
// (plan, L20 Build notes). Its place is `[data-mount="pendant-settings"]`, handed to
// pendant.mountPendantSettings with the shell's context; a change of language draws the
// page again, so L21's controls are mounted again in the new words.
import { mountPendantSettings } from '../pendant/pendant.js';

export function mountPendantSection(body, ctx) {
  const host = ctx.h('div', { class: 'pendant-settings', dataset: { mount: 'pendant-settings' } });
  body.append(host);
  const controls = mountPendantSettings(host, ctx.app);
  return { unmount() { controls?.unmount?.(); } };
}
