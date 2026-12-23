// The fake core: it answers every method of spec appendix B and sends every push, from a
// synthetic library (synthetic-data.mjs), so the front end renders and is tested before and
// without a core. `testing/fake-tauri.js` puts it behind the shell's bridge.
//
//   const core = createFakeCore({ settings: { language: 'es' }, state: ['no-model'] });
//   await core.call('library.days', { limit: 7 });
//   core.on('status', snapshot => ...);  core.onCoreError(text => ...);
//   core.force('transcription-stopped');  core.run();  (with a test scheduler)
//
// The states a screen must show can be forced (STATES): no model installed and a model that
// failed to load (MOD-6; in the words of `health`'s model check, models/store.py:343-348, row 17),
// transcription stopped (ENG-12), the core stopped (W12), low disk space (AUD-8), a recording
// in progress, paused or being transcribed (the core's `state`), first-run setup, and a clean-up
// of Deleted that failed (W32: `trash.last_error`, which the packaged app cannot be made to show). A refusal answers as the core's server does: an error with
// code -32603 and the message "<Kind>: <why>"; a method outside appendix B with -32601. A lane
// can replace or add a method with `handlers`, without editing this file. A job's work is
// scheduled with its id, `schedule(fn, ms, jobId)`, so a test can hold one job and run another.
import { createLibrary, NOW, PENDANT, TODAY } from './synthetic-data.mjs';
import { createLibraryService, FakeRefusal } from './fake-library.js';
import { createSpeakerService } from './fake-speakers.js';
import { appCore } from './fake-app.js';

export const VERSION = '1.2.0';
export const STOPPED_TEXT = 'The transcription core stopped. Quit and reopen Escuchito; saved audio is retained.';
export const NOT_RUNNING = 'The transcription core is not running';
export const STATES = Object.freeze(['no-model', 'model-failed', 'transcription-stopped', 'core-stopped', 'low-disk', 'recording', 'paused', 'transcribing', 'onboarding', 'trash-error']);
export const PUSHES = Object.freeze(['status', 'event', 'command_result', 'claim_progress', 'library_changed', 'job_progress']);

export class FakeRpcError extends Error {
  constructor(code, message, { stopped = false } = {}) {
    super(message);
    this.code = code;
    this.data = null;
    this.stopped = stopped;
  }
}

// The settings of a scratch home whose onboarding is done and consent given (Profile S), with
// the keys of spec appendix A (revision 5).
export const SETTINGS = Object.freeze({
  language: 'en', appearance: 'light', onboarding_step: 5, onboarding_complete: true, consent_accepted: true,
  source: 'mic', transcripts_dir: '/fake-core/export', deleted_retention_days: 30, model: 'parakeet-ultra-Q8_0',
  standby_enabled: true, watch_folders: [], usb_recorders: [], audio_retention_days: 30, day_parts: ['04:00', '12:00', '17:00', '22:00'],
  suggest_names: false, speaker_threshold: 0.8, disk_free_floor_gb: 5, notice_1_0_0_shown: true,
  auto_approve_speakers: false,
  auto_update_when_idle: true,
});

export function createFakeCore({ settings: given = {}, state = [], empty = false, unnamedVoices = 0, handlers: overrides = {}, schedule = (fn, ms) => setTimeout(fn, ms) } = {}) {
  for (const name of state) if (!STATES.includes(name)) throw new Error(`unknown fake core state: ${name}`);
  const flags = new Set(state);
  const subscribers = new Map(PUSHES.map(name => [name, new Set()]));
  const coreErrors = new Set();
  let settings = { ...SETTINGS, ...(flags.has('onboarding') ? { onboarding_complete: false, onboarding_step: 0, consent_accepted: false } : {}), ...given };
  let stopped = flags.has('core-stopped');
  let nextJob = 1;
  const running = new Map();

  const push = (name, payload) => schedule(() => { if (!stopped) for (const fn of [...subscribers.get(name)]) fn(payload); }, 0);
  const jobs = {
    submit(kind, fn) {
      const id = nextJob++;
      const job = { id, kind, cancelled: false, progress: fields => push('job_progress', { job_id: id, kind, state: 'running', progress: fields }) };
      running.set(id, job);
      schedule(() => {
        try {
          const result = fn(job);
          push('job_progress', job.cancelled ? { job_id: id, kind, state: 'cancelled' } : { job_id: id, kind, state: 'done', result });
        } catch (error) {
          push('job_progress', { job_id: id, kind, state: 'failed', error: error.message });
        } finally {
          running.delete(id);
        }
      }, 10, id);
      return id;
    },
    cancel(id) {
      const job = running.get(id);
      if (job) job.cancelled = true;
      return !!job;
    },
  };

  const data = { ...createLibrary({ empty }), unnamed_voices: unnamedVoices };   // see fake-speakers.js
  const app = appCore({ flags, settings: () => settings, setSettings: next => { settings = next; }, push, jobs, schedule, now: NOW, today: TODAY, pendant: PENDANT, version: VERSION });
  const library = createLibraryService({ data, settings: () => settings, push, jobs, enqueue: app.enqueue });
  app.attach({ data, deletedCount: library.deletedCount, stop: () => stop() });
  const table = { ...app.handlers, ...library.handlers, ...createSpeakerService(library.model), ...overrides };

  function stop() {
    if (stopped) return;
    stopped = true;
    for (const fn of [...coreErrors]) fn(STOPPED_TEXT);
  }

  async function call(method, params = null) {
    if (stopped) throw new FakeRpcError(null, NOT_RUNNING, { stopped: true });
    const handler = table[method];
    if (!handler) throw new FakeRpcError(-32601, `no such method: '${method}'`);
    try {
      return structuredClone(await handler(params));
    } catch (error) {
      if (error instanceof FakeRpcError) throw error;
      throw new FakeRpcError(-32603, `${error instanceof FakeRefusal ? error.kind : error.name}: ${error.message}`);
    }
  }

  return {
    call,
    methods: () => Object.keys(table).sort(),
    on(name, fn) {
      if (!subscribers.has(name)) throw new Error(`unknown push: ${name}`);
      subscribers.get(name).add(fn);
      return () => subscribers.get(name).delete(fn);
    },
    onCoreError(fn) {
      coreErrors.add(fn);
      return () => coreErrors.delete(fn);
    },
    // Force one of STATES on (or off); the front end hears it as the core would tell it.
    force(name, on = true) {
      if (!STATES.includes(name)) throw new Error(`unknown fake core state: ${name}`);
      if (name === 'core-stopped') { if (on) stop(); return; }
      if (on) flags.add(name); else flags.delete(name);
      app.changed(name);
    },
    isStopped: () => stopped,
    settings: () => ({ ...settings }),
    data,
  };
}

