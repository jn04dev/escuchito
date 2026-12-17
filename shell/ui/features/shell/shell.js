// The shell: it lays out the window (layout.js), mounts each feature into its slot, shows the
// route, keeps what the core last said (status, health, storage) and the global banners
// (banner.js), and routes the keys. `startShell(env, { features, dictionaries })` is called by
// main.js with the window; the tests call it with a fake window.
//
// THE APP CONTEXT. Every mount gets `app`:
//   app.call(method, params)   one appendix B method; a refusal also shows as an error toast
//                              with the core's words (W33); rejects with a CoreError
//   app.rpc                    the raw bridge: `call` with no toast, `native` for the shell's
//                              own commands (pickers, reveal, windows)
//   app.on(push, fn)           one of the six pushes, or 'core-error'; returns an unsubscribe
//   app.onWindowEvent(name, fn)  an event of the window itself, not of the core (the file drop:
//                              `tauri://drag-drop`, `-enter`, `-leave`); resolves to an unsubscribe
//   app.router                 `current()`, `navigate(route)`, `on(fn)` (core/router.js)
//   app.i18n                   `forModule(name)` gives a feature its translator; `locale()`,
//                              `onChange(fn)`: the language is the core's setting
//   app.keys.register(feature, element, handler)   Up, Down, Enter, Space and Esc while
//                              focus is inside `element` (core/keys.js); the shell makes the
//                              reader the fallback while it is open, none while a page is
//                              shown, else the library
//   app.toast(message, { kind })   app.menu({ anchor, label, items, onSelect })
//   app.sheet({ title, body, actions, onAction, onClose })        (ui/toast, popover, sheet)
//   app.state                  `status()`, `settings()`, `coreStopped()`, `on(fn)`
//   app.focusSearch()          app.h, app.icon, app.doc: building elements (ui/dom.js)
import { createI18n } from '../../core/i18n.js';
import { createRpc } from '../../core/rpc.js';
import { createEvents } from '../../core/events.js';
import { createRouter } from '../../core/router.js';
import { createKeys } from '../../core/keys.js';
import { dom } from '../../ui/dom.js';
import { createLayers } from '../../ui/layers.js';
import { createToaster } from '../../ui/toast.js';
import { openMenu } from '../../ui/popover.js';
import { openContextMenu } from '../../ui/context-menu.js';
import { openSheet } from '../../ui/sheet.js';
import { createThemeController } from '../../theme.js';
import { renderLayout } from './layout.js';
import { globalStates, renderBanners } from './banner.js';
import { createUpdateController } from './updates.js';

const MINUTE = 60_000;
// The language the core's settings last named, kept so that a window opened while the core is
// down still speaks it (as theme.js keeps the theme). Only the core's value is ever kept.
const LANGUAGE_KEY = 'escuchito-language';
// The version whose "Updated to version X" notice was dismissed, so it does not come back when
// the window is opened again during the same run of the core.
const DISMISSED_UPDATE_KEY = 'escuchito-updated-dismissed';
const FAILED_RESULT = /^(failed|error|exception|rejected)/i;
// The server writes a refusal as "<Kind>: <why>"; the toast shows the why.
const KIND = /^[A-Z][A-Za-z]*(Error|Refused): /;

export function startShell(env, { features, dictionaries }) {
  const doc = env.document;
  const { h, icon } = dom(doc);
  const i18n = createI18n(dictionaries);
  const t = i18n.forModule('shell');
  const rpc = createRpc(env);
  const events = createEvents(env);
  const router = createRouter(env);
  const layers = createLayers();
  const layout = renderLayout({ doc, h, icon });
  const toaster = createToaster({ doc, host: layout.toasts, t, schedule: (fn, ms) => env.setTimeout(fn, ms), cancel: id => env.clearTimeout(id) });
  const keys = createKeys(env, { focusSearch, closeTopLayer: () => layers.closeTop(), layerOpen: () => layers.size() > 0 });
  const theme = createThemeController(env);
  const state = { status: null, health: null, storage: null, updates: null, dismissedUpdate: null, coreStopped: false, busy: new Set() };
  try { state.dismissedUpdate = env.localStorage?.getItem(DISMISSED_UPDATE_KEY) ?? null; } catch { /* storage refused: the notice shows */ }
  const watchers = new Set();
  let drawn = '';
  let page = null;
  let menu = null;
  let context = null;
  let heard = 0;   // status pushes and stops seen: refreshStatus's age check

  function focusSearch() {
    layout.slots.search.querySelector('[data-search-input]')?.focus();
  }

  async function call(method, params) {
    try {
      return await rpc.call(method, params);
    } catch (error) {
      if (error.stopped) setCoreStopped(true);
      else toaster.show(t('coreRefused', { message: error.message.replace(KIND, '') }), { kind: 'error' });
      throw error;
    }
  }

  const onWindowEvent = async (name, fn) => (typeof env.__TAURI__?.event?.listen === 'function' ? env.__TAURI__.event.listen(name, fn) : () => {});

  function drawUpdateBadge(snap) {
    const version = snap?.available?.version;
    const active = snap && ['available', 'downloading', 'verifying', 'installing'].includes(snap.state) && version;
    layout.updateButton.hidden = !active;
    if (!active) return;
    const label = snap.state === 'downloading'
      ? t('updateDownloadingPill')
      : snap.state === 'verifying' || snap.state === 'installing'
        ? t('updateInstallingPill')
        : t('updateAvailablePill', { version });
    layout.updateButton.textContent = label;
    layout.updateButton.setAttribute('title', label);
  }

  const updates = createUpdateController({
    env,
    rpc,
    call,
    events,
    onWindowEvent,
    onChange: snap => { state.updates = snap; drawUpdateBadge(snap); drawBanners(); },
    onOpenUpdates: () => router.navigate({ name: 'settings', section: 'general' }),
  });

  const app = {
    doc, h, icon, call, rpc, events, router, keys, i18n, focusSearch, updates,
    on: (name, fn) => events.on(name, fn),
    onWindowEvent,
    toast: (message, options) => toaster.show(message, options),
    menu: options => {
      if (context?.isOpen()) context.close();
      return openMenu({ doc, layers, host: layout.layers, ...options });
    },
    contextMenu: options => {
      if (menu?.isOpen()) menu.close();
      if (context?.isOpen()) context.close();
      context = openContextMenu({ doc, layers, host: layout.layers, ...options });
      return context;
    },
    sheet: options => openSheet({ doc, layers, host: layout.layers, t, ...options }),
    state: {
      status: () => state.status,
      settings: () => state.status?.settings ?? null,
      coreStopped: () => state.coreStopped,
      on(fn) { watchers.add(fn); return () => watchers.delete(fn); },
    },
  };

  function drawBanners() {
    // The page shown (showRoute's), not the router's: setup shows in place of the home.
    const states = globalStates({ ...state, route: { name: layout.root.dataset.route } }).map(one => ({ ...one, busy: state.busy.has(one.id) }));
    const key = `${i18n.language()}${JSON.stringify(states)}`;
    if (key === drawn) return;
    drawn = key;
    renderBanners(layout.banners, states, { h, icon, t, locale: i18n.locale(), actions });
  }
  function changed() {
    drawBanners();
    for (const watcher of [...watchers]) watcher(app.state);
  }
  function setCoreStopped(value) {
    if (value) heard += 1;
    if (state.coreStopped === value) return;
    state.coreStopped = value;
    changed();
  }

  async function busy(id, work) {
    state.busy.add(id);
    drawBanners();
    try { await work(); } finally { state.busy.delete(id); drawBanners(); }
  }
  const actions = {
    retryCore: () => busy('core-stopped', refreshAll),
    restartTranscription: () => busy('transcription-stopped', async () => { await call('processes.restart_worker').catch(() => {}); await refreshStatus(); }),
    openModelSettings: () => router.navigate({ name: 'settings', section: 'transcription' }),
    dismissUpdated: () => {
      state.dismissedUpdate = state.updates?.completed?.version ?? null;
      try { env.localStorage?.setItem(DISMISSED_UPDATE_KEY, state.dismissedUpdate ?? ''); } catch { /* storage refused: dismissed for this window */ }
      drawBanners();
    },
  };

  function applyStatus(snapshot) {
    state.status = snapshot;
    state.coreStopped = false;
    theme.setPreference(snapshot?.settings?.appearance);
    const language = i18n.setLanguage(snapshot?.settings?.language);
    try { env.localStorage?.setItem(LANGUAGE_KEY, language); } catch { /* storage refused: nothing to keep */ }
    showRoute(router.current());
    changed();
  }
  async function ask(method) {
    try {
      return await rpc.call(method);
    } catch (error) {
      if (error.stopped) setCoreStopped(true);
      return undefined;
    }
  }
  // Replies, pushes and the core's end reach the window on separate paths, so a `status` push
  // or a stop seen can overtake the reply to an earlier ask. A reply asked before either is
  // older than what is shown.
  async function refreshStatus() {
    const asked = heard;
    const snapshot = await ask('status');
    if (snapshot !== undefined && asked === heard) applyStatus(snapshot);
  }
  // Start-up, the minute's ask and a model job's end can overlap: only the newest ask's
  // replies are applied, so an older one landing late cannot undo what a newer one showed.
  let needsAsked = 0;
  async function refreshNeeds() {
    const asked = ++needsAsked;
    const [health, storage] = await Promise.all([ask('health'), ask('storage.usage')]);
    if (asked !== needsAsked) return;
    if (health !== undefined) state.health = health;
    if (storage !== undefined) state.storage = storage;
    changed();
  }
  async function refreshAll() {
    await refreshStatus();
    if (!state.coreStopped) {
      await refreshNeeds();
      updates.refresh().catch(() => {});
      updates.scheduleStartupCheck();
    }
  }

  const PAGES = {
    settings: route => features.settings.mountSettings(layout.page, app, route.section ?? null),
    deleted: () => features.library.mountDeleted(layout.page, app),
    health: () => features.setup.mountHealth(layout.page, app),
    setup: () => features.setup.mountSetup(layout.page, app),
  };
  function showRoute(route) {
    const name = state.status && features.setup.needsSetup(state.status.settings ?? {}) ? 'setup' : route.name;
    const pageName = name in PAGES ? name : null;
    const key = pageName && `${pageName}:${route.section ?? ''}`;
    const readerOpen = name === 'reader';
    layout.root.dataset.route = name;
    layout.root.toggleAttribute('data-reader-open', readerOpen);
    layout.reader.setAttribute('aria-hidden', String(!readerOpen));
    // A page replaces the main column, so no hidden feature hears the keys there.
    keys.setFallback(readerOpen ? 'reader' : pageName ? null : 'library');
    layout.mainColumn.hidden = !!pageName;
    layout.page.hidden = !pageName;
    if ((page?.key ?? null) !== key) {
      page?.region?.unmount?.();
      layout.page.replaceChildren();
      page = pageName ? { key, region: PAGES[pageName](route) } : null;
    }
    drawBanners();
  }

  function toggleMenu(anchor, build) {
    const same = menu?.isOpen() && menu.anchor === anchor;
    if (menu?.isOpen()) menu.close();
    if (!same) menu = { ...app.menu({ anchor, ...build() }), anchor };
  }
  layout.themeButton.addEventListener('click', () => toggleMenu(layout.themeButton, () => {
    const current = state.status?.settings?.appearance ?? 'system';
    return {
      label: t('appearance'),
      items: [['system', t('themeSystem')], ['light', t('themeLight')], ['dark', t('themeDark')]].map(([id, label]) => ({ id, label, checked: id === current })),
      // Only `status` sets the theme: the core pushes one after each change, and the bridge can
      // hand this reply over after a newer choice or push. A refusal shows as call's toast.
      onSelect: id => call('settings.set', { values: { appearance: id } }).catch(() => {}),
    };
  }));
  layout.updateButton.addEventListener('click', () => router.navigate({ name: 'settings', section: 'general' }));
  layout.moreButton.addEventListener('click', () => toggleMenu(layout.moreButton, () => ({
    label: t('more'),
    items: [
      { id: 'settings', label: t('settings') },
      { id: 'check-updates', label: t('checkForUpdates') },
      { id: 'deleted', label: t('deleted') },
      { id: 'health', label: t('healthCheck') },
    ],
    onSelect: id => {
      if (id === 'check-updates') {
        router.navigate({ name: 'settings', section: 'general' });
        updates.check({ userInitiated: true }).catch(() => {});
        return;
      }
      router.navigate(id === 'settings' ? { name: 'settings', section: null } : { name: id });
    },
  })));

  events.on('status', snapshot => { heard += 1; applyStatus(snapshot); });
  events.on('core-error', error => { if (error.stopped) setCoreStopped(true); else env.console?.warn?.(error.message); });
  events.on('library_changed', () => { ask('storage.usage').then(storage => { if (storage !== undefined) { state.storage = storage; changed(); } }); });
  events.on('job_progress', job => { if (job?.kind === 'models.download' && ['done', 'failed', 'cancelled'].includes(job.state)) refreshNeeds(); });
  events.on('command_result', row => {
    if (FAILED_RESULT.test(String(row?.result ?? ''))) toaster.show(t('commandFailed', { result: row.result }), { kind: 'error' });
  });
  events.on('event', ev => {
    if (ev?.kind !== 'usb_import_done' || !ev.payload) return;
    const { volume_uuid: volumeUuid, label = 'USB recorder', mount_path: mountPath, imported_count: count = 0, skipped_duplicates: skipped = 0 } = ev.payload;
    const message = count === 1
      ? t('usbImportedOne', { label })
      : count > 1
        ? t('usbImportedMany', { count, label })
        : t('usbImportedNone', { label, skipped });
    const action = volumeUuid && mountPath
      ? { label: t('usbEject'), onClick: () => call('usb.eject', { volume_uuid: volumeUuid }).then(() => toaster.show(t('usbEjected', { label }))).catch(() => {}) }
      : null;
    toaster.show(message, { kind: 'info', timeout: 8000, action });
  });
  i18n.onChange(language => {
    doc.documentElement.setAttribute('lang', language);
    layout.relabel(t);
    drawUpdateBadge(updates.snapshot());
    drawBanners();
  });

  (doc.querySelector('#app') ?? doc.body).replaceChildren(layout.root);
  try { i18n.setLanguage(env.localStorage?.getItem(LANGUAGE_KEY)); } catch { /* storage refused: English until the core answers */ }
  doc.documentElement.setAttribute('lang', i18n.language());
  layout.relabel(t);
  features.library.mountCalendar(layout.slots.calendar, app);
  features.pendant.mountPendantStatus(layout.slots.pendant, app);
  features.library.mountSearch(layout.slots.search, app);
  features.speakers.mountPeople(layout.slots.people, app);
  features.speakers.mountVoices(layout.slots.voices, app);
  features.library.mountRecent(layout.slots.recent, app);
  features.reader.mountReader(layout.slots.reader, app);
  features.setup.mountNotice(layout.slots.notice, app);
  router.on(showRoute);
  router.start();
  keys.start();
  showRoute(router.current());
  // Listen before the first ask, so no push between the two is missed.
  // A bridge that cannot listen still answers calls: ask anyway.
  events.start().catch(() => false).then(refreshAll);
  env.setInterval(() => { if (!state.coreStopped) refreshNeeds(); }, MINUTE);
  return app;
}
