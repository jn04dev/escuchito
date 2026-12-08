// The shell started in a fake window (fake-dom.js) over the fake core, behind the fake bridge
// (fake-tauri.js), for tests of the shell and of what a feature sees of it. The features record
// each mount (which function, into which slot, with what) in `mounted`, unless `overrides`
// gives a feature's own functions. `wrap(core)` puts something between the bridge and the
// core (a held reply, say). `settle()` runs twelve rounds of: the fake core's scheduled work
// (its `schedule` queue), then one turn for the replies and pushes it started to land. The
// window's own timers never run: `setTimeout` callbacks (a toast's close, say) are kept and not
// returned, and intervals are kept and returned as `intervals`, not run.
//
//   const { doc, core, app, settle, banners } = await startInFakeWindow({ core: { state: ['no-model'] } });
import { createDocument } from './fake-dom.js';
import { createFakeCore } from './fake-core.js';
import { installFakeTauri } from './fake-tauri.js';
import { strictDictionaries } from './strict-i18n.js';
import { DICTIONARIES, FEATURES } from '../main.js';
import { startShell } from '../features/shell/shell.js';

function spyFeatures(overrides = {}) {
  const mounted = [];
  const features = {};
  for (const [name, module] of Object.entries(FEATURES)) {
    features[name] = { ...module };
    for (const [fn, impl] of Object.entries(module)) {
      if (typeof impl !== 'function' || !fn.startsWith('mount')) continue;
      features[name][fn] = (host, app, ...rest) => {
        mounted.push([`${name}.${fn}`, host.dataset.slot, ...rest]);
        return { unmount: () => mounted.push([`unmount ${name}.${fn}`]) };
      };
    }
    Object.assign(features[name], overrides[name]);
  }
  return { features, mounted };
}

export async function startInFakeWindow({ core: coreOptions = {}, fakeCore = null, wrap = core => core, hash = '', overrides, stored = {}, native } = {}) {
  const doc = createDocument();
  const host = doc.createElement('div');
  host.id = 'app';
  doc.body.append(host);
  const timers = [];
  const later = [];
  const intervals = [];
  const core = fakeCore ?? createFakeCore({ ...coreOptions, schedule: fn => timers.push(fn) });
  let current = hash;
  const hashListeners = [];
  const env = {
    document: doc, console: { warn() {}, error() {}, log() {} },
    location: {
      search: '',
      get hash() { return current; },
      set hash(value) { const next = value.startsWith('#') ? value : `#${value}`; if (next !== current) { current = next; hashListeners.forEach(fn => fn()); } },
    },
    addEventListener: (type, fn) => { if (type === 'hashchange') hashListeners.push(fn); },
    removeEventListener() {},
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    localStorage: { getItem: key => stored[key] ?? null, setItem: (key, value) => { stored[key] = String(value); } },
    getComputedStyle: () => ({ getPropertyValue: () => '#F5F1E9' }),
    setTimeout: fn => later.push(fn), clearTimeout() {},
    setInterval: (fn, ms) => intervals.push({ fn, ms }), clearInterval() {},
  };
  const { windowCalls } = installFakeTauri(env, wrap(core), { native });
  const { features, mounted } = spyFeatures(overrides);
  const settle = async () => { for (let round = 0; round < 12; round += 1) { while (timers.length) timers.shift()(); await new Promise(done => setImmediate(done)); } };
  const app = startShell(env, { features, dictionaries: strictDictionaries(DICTIONARIES) });
  await settle();
  const banners = () => [...doc.querySelectorAll('.banner')].map(banner => banner.dataset.state);
  return { doc, env, core, app, mounted, settle, banners, windowCalls, intervals, stored, root: doc.querySelector('.app') };
}

