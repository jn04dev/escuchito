// What the pendant feature's regions share in one window: the translator, the core's last
// `status` as the shell keeps it, the core's commands followed to their end (commands.js), and
// the feature's own state of things in progress (a Check pendant asked for, a recording
// command on its way), so that the sidebar's foot, Settings' Pendant section and the setup
// step agree. One per `app`; a region redraws on `on(fn)`.
import { createCommands } from './commands.js';

const contexts = new WeakMap();

export function pendantContext(app) {
  if (!contexts.has(app)) contexts.set(app, createContext(app));
  return contexts.get(app);
}

function createContext(app) {
  const t = app.i18n.forModule('pendant');
  const local = {};
  const listeners = new Set();
  const changed = () => { for (const fn of [...listeners]) fn(); };
  // What a press or a push said ahead of the core's next status (a scan begun, a claim's
  // phase): each status carries the core's own state, so it replaces every guess.
  const guesses = new Set();
  let seen = null;
  app.state.on(changed);
  app.state.on(() => {
    const status = app.state.status();
    if (!status || status === seen) return;
    seen = status;
    if (!guesses.size) return;
    for (const key of guesses) local[key] = null;
    guesses.clear();
    changed();
  });
  app.i18n.onChange(changed);
  return {
    app,
    t,
    commands: createCommands(app),
    status: () => app.state.status(),
    device: () => app.state.status()?.device ?? null,
    stopped: () => app.state.coreStopped(),
    locale: () => app.i18n.locale(),
    language: () => app.i18n.language(),
    local,
    // Change the feature's own state and redraw every region.
    set(patch) { Object.assign(local, patch); changed(); },
    // The same, for what holds only until the core's next status.
    guess(patch) { Object.assign(local, patch); for (const key of Object.keys(patch)) guesses.add(key); changed(); },
    changed,
    on(fn) { listeners.add(fn); return () => listeners.delete(fn); },
  };
}
