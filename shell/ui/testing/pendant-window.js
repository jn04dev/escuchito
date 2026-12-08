// The shell in a fake window (shell-window.js) with the pendant feature's real functions
// mounted and its fake core wrapped by fake-pendant.js, for the pendant feature's tests (L21).
// The clock of the window is the test's: times are shown in America/Mazatlan. After each test
// every pendant region it mounted is unmounted, so no timer of a recording outlives the test.
//
//   const w = await startPendant({ state: { device: { claimed: false } } });
//   w.foot()                    the sidebar foot's text, w.find('[data-action="check"]')
//   await w.press('check')      clicks the control with that data-action and settles
//   w.core.pendant.set({...})   (fake-pendant.js), then await w.settle()
import { afterEach } from 'node:test';
import { createFakeCore } from './fake-core.js';
import { withPendant } from './fake-pendant.js';
import { startInFakeWindow } from './shell-window.js';
import * as feature from '../features/pendant/pendant.js';

process.env.TZ = 'America/Mazatlan';

const mounted = [];
const pendant = Object.fromEntries(Object.entries(feature).map(([name, fn]) => [name,
  typeof fn === 'function' && name.startsWith('mount') ? (...args) => { const handle = fn(...args); mounted.push(handle); return handle; } : fn]));
// Each test's regions, mounted by the shell or by the test through `w.mount`.
afterEach(() => { for (const handle of mounted.splice(0)) handle.unmount(); });

// What a node reads as, each text and element apart as a reader hears them: "Firmware 3.0.19".
const words = node => (node.childNodes?.length ? node.childNodes.map(words).join(' ') : node.textContent ?? '');
export const text = node => (node ? words(node) : '').replace(/\s+/g, ' ').trim();

export async function startPendant({ core: coreOptions = {}, state = {}, answers = {}, hash = '', native, stored } = {}) {
  const timers = [];
  const base = createFakeCore({ ...coreOptions, schedule: fn => timers.push(fn) });
  const core = withPendant(base, { state, answers });
  const window = await startInFakeWindow({ fakeCore: core, hash, native, stored, overrides: { pendant } });
  const settle = async () => {
    for (let round = 0; round < 12; round += 1) {
      while (timers.length) timers.shift()();
      await window.settle();
    }
  };
  await settle();
  const { doc } = window;
  const find = selector => doc.querySelector(selector);
  const foot = () => text(find('[data-slot="pendant"]'));
  async function press(action, scope = doc) {
    const control = scope.querySelector(`[data-action="${action}"]`);
    if (!control) throw new Error(`no control with data-action="${action}"`);
    control.click();
    await settle();
    return control;
  }
  // Mount one of the feature's other regions (Settings' Pendant section, the setup step).
  function mount(name) {
    const host = doc.createElement('div');
    host.dataset.test = name;
    doc.body.append(host);
    pendant[name](host, window.app);
    return host;
  }
  return { ...window, core, settle, find, foot, press, mount, text };
}
