// For the setup tests only: the shell started in the fake window over the fake core
// (testing/shell-window.js) with this feature's real functions, and the two embedded controls
// (L20's model step, L21's pairing step) replaced by recorders, so a test sees where and when
// each is mounted. `embedded` lists `[mount|unmount, name, slot]` in order.
import { startInFakeWindow } from '../../testing/shell-window.js';
import { FakeEvent } from '../../testing/fake-dom.js';
import * as setup from './setup.js';
import { renderSetup } from './setup-page.js';

export async function startSetup({ core = {}, hash = '', stored, wrap } = {}) {
  const embedded = [];
  const recorder = name => host => {
    embedded.push(['mount', name, host.dataset.embed]);
    host.append(host.ownerDocument.createTextNode(`[${name}]`));
    return { unmount: () => embedded.push(['unmount', name]) };
  };
  const embeds = { modelStep: recorder('model'), pairingStep: recorder('pairing') };
  const overrides = { setup: { ...setup, mountSetup: (host, app) => renderSetup(host, app, embeds) } };
  const win = await startInFakeWindow({ core, hash, overrides, stored, ...(wrap ? { wrap } : {}) });
  const page = () => win.doc.querySelector('[data-slot="page"]');
  const step = () => page().querySelector('[data-step]')?.dataset.step ?? null;
  const press = async action => {
    const button = page().querySelector(`[data-action="${action}"]`);
    if (!button) throw new Error(`no ${action} button on step ${step()}`);
    button.click();
    await win.settle();
  };
  const tick = async name => {
    const box = page().querySelector(`input[name="${name}"]`);
    box.checked = true;
    box.dispatchEvent(new FakeEvent('change', { bubbles: true }));
    await win.settle();
  };
  const type = async (name, value) => {
    const field = page().querySelector(`input[name="${name}"]`);
    field.value = value;
    field.dispatchEvent(new FakeEvent('input', { bubbles: true }));
    await win.settle();
  };
  return { ...win, embedded, page, step, press, tick, type };
}
