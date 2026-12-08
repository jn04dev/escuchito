// The shell's bridge, faked over the fake core: `window.__TAURI__` as the app's webview has it
// (`withGlobalTauri`), behaving as src-tauri/src/main.rs does. `invoke('rpc', ...)` answers
// with the core's result or rejects with a plain string, the error frame's message; a push
// arrives as the Tauri event `core-event` whose payload is the frame `{ type, event, payload }`;
// the core ending arrives as `core-error` with the shell's text. The shell's own commands
// (pickers, reveal, windows) answer as a user who picks nothing would, unless `native` gives
// other answers; `event.emit` sends a window event as Tauri's API does (a file drop). The
// window's appearance calls are kept in `windowCalls`. `convertFileSrc` gives a kept file the
// asset protocol's URL in the form Tauri uses over http (http://asset.localhost/<path>), which a
// page can be served.
//
// testing/fake.html loads the front end over it, with the scenario of `scenarioFromQuery`:
// `?lang=es&theme=dark&state=no-model,low-disk&library=empty`, and a pendant state by name
// (`&pendant=recording`, pendant-scenarios.js).
import { createFakeCore, PUSHES } from './fake-core.js';
import { pendantScenario } from './pendant-scenarios.js';

const NATIVE = Object.freeze({
  choose_files: () => [], choose_folder: () => null, reveal_path: () => null,
  show_main_window: () => null, hide_compact_window: () => null, quit_app: () => null,
});

export function installFakeTauri(env, core, { native = {} } = {}) {
  const answers = { ...NATIVE, ...native };
  const listeners = new Map();
  const emit = (name, payload) => { for (const handler of [...(listeners.get(name) ?? [])]) handler({ event: name, payload }); };
  for (const name of PUSHES) core.on(name, payload => emit('core-event', { type: 'event', event: name, payload }));
  core.onCoreError(text => emit('core-error', text));
  const windowCalls = [];
  env.__TAURI__ = {
    core: {
      convertFileSrc: (path, protocol = 'asset') => `http://${protocol}.localhost/${encodeURIComponent(path)}`,
      async invoke(command, args) {
        if (command === 'rpc') {
          try {
            return await core.call(args?.method, args?.params ?? null);
          } catch (error) {
            throw error.message;
          }
        }
        if (command in answers) return answers[command](args);
        throw `command ${command} not found`;
      },
    },
    event: {
      async listen(name, handler) {
        if (!listeners.has(name)) listeners.set(name, new Set());
        listeners.get(name).add(handler);
        return () => listeners.get(name).delete(handler);
      },
      async emit(name, payload) { emit(name, payload); },
    },
    window: {
      getCurrentWindow: () => ({
        setTheme: async theme => { windowCalls.push(['setTheme', theme]); },
        setBackgroundColor: async colour => { windowCalls.push(['setBackgroundColor', colour]); },
      }),
    },
  };
  return { core, windowCalls };
}

export function scenarioFromQuery(search) {
  const query = new URLSearchParams(search);
  return {
    settings: { language: query.get('lang') ?? 'en', appearance: query.get('theme') ?? 'light' },
    state: query.getAll('state').flatMap(value => value.split(',')).filter(Boolean),
    empty: query.get('library') === 'empty',
  };
}

// For testing/fake.html: the fake core of the page's scenario, behind the bridge.
export function installFromPage(env) {
  const core = pendantScenario(createFakeCore(scenarioFromQuery(env.location.search)), env.location.search);
  env.fakeCore = core;
  return installFakeTauri(env, core);
}
