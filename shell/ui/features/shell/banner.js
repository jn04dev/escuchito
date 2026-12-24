// The global banners: the plain states of UI-17 that hold for the whole app, and AUD-8's
// low-disk warning on the home screen. `globalStates` decides which show, from what the core
// told us; `renderBanners` draws them.
//
//   core-stopped           the core process ended (W12): the shell's core-error, or every call
//                          failing as a stopped core. It shows alone: nothing else the core
//                          told us still holds. Action: Retry connection.
//   transcription-stopped  status.transcription_stopped (ENG-12, W13 as it changes): the
//                          worker exited unexpectedly a fourth time in an hour and is not
//                          restarted. Action: restart, through processes.restart_worker.
//   mic-stopped            status.mic_stopped: the last recording ended because the microphone
//                          stopped sending audio and could not be reopened. The next one clears it.
//   no-model               health's model check is `warning`: no usable model installed
//                          (MOD-6); recordings stay queued. Action: the model's download.
//   model-failed           health's model check is `error`: the file found was refused, or
//                          (deferred row 17, recorded by L33) the model failed to load. The
//                          check's detail, the core's own words, is shown under it.
//   low-disk               storage.usage's disk.low: free space under disk_free_floor_gb
//                          (AUD-8). Home screen only; it stops nothing and asks nothing.
//   update-ready           updater.status's auto.state is `ready`: a verified update waits for
//                          an idle window, when Escuchito restarts to install it. Quiet: no
//                          action, nothing to decide.
//   update-done            updater.status's `completed`: this start follows an update's swap.
//                          Shown until dismissed (`dismissedUpdate`, the version dismissed).

const HOME = new Set(['home', 'search', 'reader']);
const GB = 1_000_000_000;

export function globalStates({ coreStopped, status, health, storage, route, updates = null, dismissedUpdate = null }) {
  if (coreStopped) return [{ id: 'core-stopped', tone: 'danger' }];
  const states = [];
  if (status?.transcription_stopped === true) states.push({ id: 'transcription-stopped', tone: 'danger' });
  if (status?.mic_stopped === true) states.push({ id: 'mic-stopped', tone: 'danger' });
  const model = health?.checks?.find(check => check.id === 'model');
  if (model?.status === 'warning') states.push({ id: 'no-model', tone: 'warning' });
  if (model?.status === 'error') states.push({ id: 'model-failed', tone: 'danger', detail: String(model.detail ?? '') });
  const disk = storage?.disk;
  if (disk?.low === true && HOME.has(route?.name)) states.push({ id: 'low-disk', tone: 'warning', free_bytes: disk.free_bytes, floor_gb: disk.floor_gb });
  const done = updates?.completed?.version;
  if (typeof done === 'string' && done && done !== dismissedUpdate) states.push({ id: 'update-done', tone: 'info', version: done });
  const ready = updates?.auto;
  if (ready?.enabled === true && ready.state === 'ready' && typeof ready.version === 'string' && ready.version) {
    states.push({ id: 'update-ready', tone: 'info', version: ready.version });
  }
  return states;
}

// Each state's words (shell language keys), icon and action. The lint sees only quoted keys in
// a call of `t`; i18n-tables.test.mjs checks the keys of this table and of BUSY.
export const SHOWN = Object.freeze({
  'core-stopped': { icon: 'stopped', title: 'coreStoppedTitle', body: 'coreStoppedBody', action: ['retryConnection', 'retryCore'], alert: true },
  'transcription-stopped': { icon: 'stopped', title: 'transcriptionStoppedTitle', body: 'transcriptionStoppedBody', action: ['restartTranscription', 'restartTranscription'] },
  'mic-stopped': { icon: 'stopped', title: 'micStoppedTitle', body: 'micStoppedBody', alert: true },
  'no-model': { icon: 'warning', title: 'noModelTitle', body: 'noModelBody', action: ['downloadModel', 'openModelSettings'] },
  'model-failed': { icon: 'stopped', title: 'modelFailedTitle', body: 'modelFailedBody', action: ['modelSettings', 'openModelSettings'] },
  'low-disk': { icon: 'disk', title: 'lowDiskTitle', body: 'lowDiskBody' },
  'update-done': { icon: 'check', title: 'updatedTitle', body: 'updatedBody', action: ['dismiss', 'dismissUpdated'] },
  'update-ready': { icon: 'download', title: 'updateReadyTitle', body: 'updateReadyBody' },
});

// The words of an action at work, for the two states whose action takes a while; another
// state's action keeps its label.
export const BUSY = Object.freeze({ 'core-stopped': 'retrying', 'transcription-stopped': 'restarting' });

function gigabytes(bytes, locale) {
  return `${new Intl.NumberFormat(locale, { maximumFractionDigits: 1 }).format((Number(bytes) || 0) / GB)} GB`;
}

// `actions` holds retryCore, restartTranscription, openModelSettings and dismissUpdated. A state with
// `busy: true` shows its action disabled, as "Restarting…" or "Retrying…".
export function renderBanners(host, states, { h, icon, t, locale, actions }) {
  host.replaceChildren(...states.map(state => {
    const shown = SHOWN[state.id];
    const values = state.id === 'low-disk' ? { free: gigabytes(state.free_bytes, locale), floor: gigabytes((state.floor_gb ?? 0) * GB, locale) }
      : state.version ? { version: state.version } : {};
    const [label, act] = shown.action ?? [];
    const actionWords = (state.busy && BUSY[state.id]) || label;
    return h('div', { class: `banner banner-${state.tone}`, role: shown.alert ? 'alert' : null, dataset: { state: state.id } },
      h('span', { class: 'banner-icon' }, icon(shown.icon)),
      h('div', { class: 'banner-text' },
        h('p', { class: 'banner-title' }, t(shown.title, values)),
        h('p', { class: 'banner-body' }, t(shown.body, values)),
        state.detail ? h('p', { class: 'banner-detail' }, state.detail) : null),
      label ? h('button', { type: 'button', class: 'button banner-action', disabled: !!state.busy, on: { click: () => actions[act]() } },
        t(actionWords)) : null);
  }));
}
