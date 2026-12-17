// In-app update controller shared between the top bar badge, More/tray menu, and Settings.
// Keeps quiet startup checks non-blocking and fail-silent while offline, tracks live download
// progress through `job_progress`, and triggers clean app exit once the core hands off to the
// detached atomic swapper. The core's idle auto-updater (`auto` in updater.status) uses the same
// `updater.install` job, so an automatic install quits the window the same way; its background
// download (`updater.auto_download`) only asks for a fresh status when it ends. `completed` names
// the version a swap just installed (the "Updated to version X" notice).

const STARTUP_DELAY_MS = 3_000;

const EMPTY_STATE = Object.freeze({
  current_version: '',
  state: 'idle',
  last_checked_at: null,
  available: null,
  error: null,
  check_job_id: null,
  install_job_id: null,
  progress: null,
  blocked_reason: null,
  install_eligible: true,
  install_ineligible_reason: null,
  auto: null,
  completed: null,
});
const AUTO_DOWNLOAD = 'updater.auto_download';

export function createUpdateController({ env, rpc, call, events, onWindowEvent, onChange, onOpenUpdates }) {
  let state = { ...EMPTY_STATE };
  let startupScheduled = false;
  let quitRequested = false;
  const listeners = new Set();

  function emit() {
    const snap = snapshot();
    onChange?.(snap);
    for (const fn of [...listeners]) fn(snap);
  }

  function snapshot() {
    return {
      ...state,
      available: state.available ? { ...state.available } : null,
      progress: state.progress ? { ...state.progress } : null,
      auto: state.auto ? { ...state.auto } : null,
      completed: state.completed ? { ...state.completed } : null,
    };
  }

  function apply(next) {
    if (!next || typeof next !== 'object') return;
    state = { ...EMPTY_STATE, ...next };
    emit();
  }

  async function refresh() {
    try {
      const next = await rpc.call('updater.status');
      apply(next);
      return next;
    } catch {
      return null;
    }
  }

  async function check({ userInitiated = true } = {}) {
    if (userInitiated) {
      state = { ...state, state: 'checking', error: null };
      emit();
    }
    try {
      const reply = userInitiated
        ? await call('updater.check', { user_initiated: true })
        : await rpc.call('updater.check', { user_initiated: false });
      if (reply?.status) apply(reply.status);
      return reply;
    } catch (error) {
      if (userInitiated) {
        state = { ...state, state: 'failed', error: String(error?.message ?? error) };
        emit();
      }
      return null;
    }
  }

  async function install() {
    const version = state.available?.version ?? null;
    try {
      const reply = await call('updater.install', version ? { version } : null);
      if (reply?.job_id) {
        state = {
          ...state,
          state: 'downloading',
          error: null,
          install_job_id: reply.job_id,
          progress: { stage: 'downloading', done: 0, total: state.available?.size_bytes ?? 0 },
        };
        emit();
      }
      return reply;
    } catch (error) {
      await refresh();
      throw error;
    }
  }

  async function cancel() {
    try {
      const reply = await call('updater.cancel');
      await refresh();
      return reply;
    } catch {
      return { cancelled: false };
    }
  }

  function scheduleStartupCheck() {
    if (startupScheduled) return;
    startupScheduled = true;
    env.setTimeout(() => {
      check({ userInitiated: false }).catch(() => {});
    }, STARTUP_DELAY_MS);
  }

  events.on('job_progress', job => {
    if (job?.kind === AUTO_DOWNLOAD) {
      if (['done', 'failed', 'cancelled'].includes(job.state)) refresh();
      return;
    }
    if (job?.kind === 'updater.check') {
      if (job.state === 'done' && job.result) apply(job.result);
      else if (job.state === 'failed') {
        state = { ...state, state: 'failed', error: String(job.error ?? ''), check_job_id: null };
        emit();
        refresh();
      }
      return;
    }
    if (job?.kind !== 'updater.install') return;
    if (job.state === 'running' && job.progress) {
      const stage = job.progress.stage || 'downloading';
      state = { ...state, state: stage, error: null, install_job_id: job.job_id, progress: { ...job.progress } };
      emit();
      return;
    }
    if (job.state === 'done') {
      if (job.result?.ready_to_quit === true) {
        state = { ...state, state: 'installing', install_job_id: null };
        emit();
        if (!quitRequested) {
          quitRequested = true;
          rpc.native('quit_app').catch(() => {});
        }
        return;
      }
      refresh();
      return;
    }
    if (job.state === 'cancelled') {
      state = { ...state, state: state.available ? 'available' : 'idle', install_job_id: null, progress: null };
      emit();
      refresh();
      return;
    }
    if (job.state === 'failed') {
      state = { ...state, state: 'failed', error: String(job.error ?? ''), install_job_id: null, progress: null };
      emit();
      refresh();
    }
  });

  onWindowEvent('check-for-updates', () => {
    onOpenUpdates?.();
    check({ userInitiated: true }).catch(() => {});
  }).catch(() => {});

  return {
    snapshot,
    refresh,
    check,
    install,
    cancel,
    scheduleStartupCheck,
    on(fn) {
      listeners.add(fn);
      return () => listeners.delete(fn);
    },
  };
}
