// The app half of the fake core: the methods app_service.py serves itself (ping, status,
// settings, command, command.result, device.*, health, shutdown) and the short service
// methods of the models, the storage and the worker restart, in their real shapes. The forced
// states (fake-core.js STATES) show here: `status` carries `transcription_stopped`, `health`
// the model check (`warning` when no model is installed, `error` when it failed to load, in
// the words of L33's models/store.py health_check: deferred row 17), `storage.usage` the low
// disk, and `models.list` the speech model's install state.
// `settings.set` checks the values given as settings.py does, in fake-settings.js.
import { refuse } from './fake-library.js';
import { checkSettings } from './fake-settings.js';

const KINDS = new Set(['start_capture', 'stop_capture', 'end_session', 'switch_source', 'accept_failover', 'decline_failover',
  'sync_now', 'sync_cancel', 'add_marker', 'set_title', 'rename_session', 'retry_segment', 'retry_session', 'ingest_paths',
  'reingest_file', 'shutdown_for_update']);
const GB = 1_000_000_000;
const FILE = '/fake-core/models/parakeet-ultra-Q8_0/parakeet-ultra-Q8_0.gguf';
// The core's obsolete list (models/store.py `obsolete_repos`): the first a folder, the second a link.
const OBSOLETE = Object.freeze([
  { repo: 'mlx-community/whisper-large-v3-turbo', path: '/fake-core/hf/models--mlx-community--whisper-large-v3-turbo', kind: 'directory', bytes: 1_610_000_000 },
  { repo: 'mlx-community/Qwen3-4B-Instruct-2507-4bit', path: '/fake-core/hf/models--mlx-community--Qwen3-4B-Instruct-2507-4bit', kind: 'symlink', bytes: 0 },
]);
const MODELS = [
  { id: 'parakeet-ultra-Q8_0', kind: 'speech', name: 'Parakeet Ultra (Q8_0)', file: 'parakeet-ultra-Q8_0.gguf', size: 740363168, licence: 'CC-BY-4.0', archive: false },
  { id: 'Nemotron-3-Diarization-Q8_0', kind: 'diarization', name: 'Nemotron 3 Diarization (Q8_0)', file: 'Nemotron-3-Diarization-Q8_0.gguf', size: 108664384, licence: 'OpenMDW-1.1', archive: false },
  { id: 'sherpa-onnx-pyannote-segmentation-3-0', kind: 'segmentation', name: 'pyannote segmentation 3.0', file: 'sherpa-onnx-pyannote-segmentation-3-0.tar.bz2', size: 6958444, licence: 'MIT', archive: true },
  { id: '3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced', kind: 'voiceprint', name: '3D-Speaker CAM++', file: '3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx', size: 28_000_000, licence: 'Apache-2.0', archive: false },
];
// Refused while the core is recording, paused or transcribing (app_service.py settings.set).
const SENSITIVE = ['source', 'transcripts_dir', 'model', 'standby_enabled', 'watch_folders', 'usb_recorders'];

export function appCore({ flags, settings, setSettings, push, jobs, schedule, now, today, pendant, version }) {
  let library = null;
  let nextCommand = 1;
  let nextEvent = 1;
  const commands = new Map();
  const installed = new Set(['parakeet-ultra-Q8_0', 'sherpa-onnx-pyannote-segmentation-3-0']);
  const stamp = `${now}-07:00`;

  // The core's `state` (app_service.py `_snapshot`): a session recording or paused comes
  // first, then a part being transcribed, read from the queue as the core reads it (:272).
  const capture = () => ['recording', 'paused'].find(name => flags.has(name));
  const capturing = () => capture() !== undefined;
  // The queue's parts (app_service.py:253): the library's failed parts, and with `transcribing`
  // forced, the part the worker claimed from the session last finished (900).
  function queue() {
    const failed = library.data.recordings.flatMap(r => r.segments.filter(s => s.status === 'failed').map(s => ({
      id: s.id, session_id: r.id, status: 'failed', source: 'mic', duration_s: s.duration_s, error: 'The audio could not be decoded' })));
    const claimed = { id: 9001, session_id: 900, status: 'transcribing', source: settings().source, duration_s: 1200, error: null };
    return flags.has('transcribing') ? [claimed, ...failed] : failed;
  }
  // The storage guard's last verdicts (app_service.py `_snapshot`): null in first-run setup, a
  // fresh home where the guard has not run, else what it writes for the pendant's readings.
  const verdicts = () => Object.fromEntries(['storage_pressure_tier', 'storage_health', 'storage_staleness']
    .map(key => [key, flags.has('onboarding') ? null : pendant[key]]));
  const appState = (parts = queue()) =>capture() ?? (parts.some(part => part.status === 'transcribing') ? 'transcribing' : 'idle');
  function snapshot() {
    const parts = queue();
    const stoppedWorker = flags.has('transcription-stopped');
    return {
      version, state: appState(parts),
      session: capturing() ? { id: 900, status: 'open', live_state: capture() === 'recording' ? 'capturing' : 'waiting_source', source: settings().source, capture_started_at: `${today}T15:20:00-07:00`, duration_s: 1200 } : null,
      queue: parts, processing: [],
      device: {
        claimed: true, id: pendant.address, name: pendant.name, advertised_name: 'Omi', nickname: pendant.name, pairing: { phase: 'idle' },
        presence: 'connected', sync: null, clock: null, info: { firmware_revision: '3.0.19', hardware_revision: 'CV1', model_number: 'Omi', checked_at: stamp },
        battery: pendant.battery, storage_percent: 3, storage_bytes: pendant.storage_bytes, storage_files: pendant.storage_files,
        last_seen_at: pendant.last_seen_at, battery_updated_at: pendant.last_seen_at, storage_updated_at: pendant.last_seen_at,
        battery_stale: false, storage_stale: false, ...verdicts(),
      },
      processes: { supervisor: true, worker: !stoppedWorker }, transcription_stopped: stoppedWorker, mic_stopped: false,
      settings: { ...settings() }, errors: stoppedWorker ? ['worker exited (-11)'] : [],
      // trash.py:240, in the core's words (app_service.py:618-619 joins them).
      trash: { deleted_count: library.deletedCount(), last_error: flags.has('trash-error') ? 'File changed since Trash was requested; left untouched' : '' },
      recognised_devices: [], recognition: { phase: 'idle' },
      empty: { paired: { address: pendant.address, short_id: pendant.address.slice(0, 8), name: pendant.name, count: pendant.storage_files,
        count_read_at: pendant.last_seen_at, last_import_at: stamp, link: null, reason: null, run: null }, recognised: {}, session: {} },
    };
  }
  const pushStatus = () => push('status', snapshot());

  function enqueue(kind, payload) {
    const id = nextCommand++;
    commands.set(id, { id, done_at: null, result: null });
    schedule(() => {
      const row = commands.get(id);
      Object.assign(row, { done_at: stamp, result: 'ok' });
      if (kind === 'start_capture') flags.add('recording');
      // A user stop caps the part and leaves the session open as it was (capture/controller.py
      // `stop_capture`, :171-195; from paused no source is live and it does nothing,
      // device_controller.py:688-692), so the state holds until Finish. Finish closes the
      // session (pipeline/sessions.py `close_session`: status 'ended', live_state NULL).
      if (kind === 'end_session') for (const name of ['recording', 'paused']) flags.delete(name);
      // worker_commands.py `rename_session`: the title, trimmed, is the user's; library_changed.
      const renamed = kind === 'rename_session' && library.data.recordings.find(r => r.id === payload?.session_id);
      if (renamed && String(payload.title ?? '').trim()) { Object.assign(renamed, { title: payload.title.trim(), title_source: 'user' }); push('library_changed', {}); }
      push('command_result', { ...row });
      pushStatus();
    }, 20);
    return id;
  }

  function modelCheck() {
    // A failed load in L33's words (models/store.py health_check, :343-348), synthetic values.
    if (flags.has('model-failed')) return { id: 'model', status: 'error', detail: `${FILE} (app) failed to load (RuntimeError: out of memory); recordings wait until it loads: it is tried again every 10 minutes, at once when the file changes, and when the worker restarts` };
    if (flags.has('no-model') || !installed.has(settings().model)) return { id: 'model', status: 'warning', detail: 'The speech model is not installed; recordings wait until it is' };
    return { id: 'model', status: 'ok', detail: `${FILE} (app)` };
  }
  const isInstalled = id => installed.has(id) && !(id === 'parakeet-ultra-Q8_0' && flags.has('no-model'));
  const status = id => ({ id, installed: isInstalled(id), where: isInstalled(id) ? 'app' : null,
    path: isInstalled(id) ? `/fake-core/models/${id}/${MODELS.find(m => m.id === id).file}` : null, problem: null });
  const model = given => MODELS.find(m => m.id === given?.id) ?? refuse('ModelError', 'a model id is required');
  const downloads = new Map();
  const obsolete = { shown: null, removed: new Set() };
  let updateState = {
    current_version: version,
    state: 'idle',
    last_checked_at: null,
    available: null,
    error: null,
    check_job_id: null,
    install_job_id: null,
    progress: null,
    install_eligible: true,
    install_ineligible_reason: null,
  };
  const updateBlockedReason = () => (appState() !== 'idle' ? 'Finish active recording before installing update.' : null);
  // The core's idle auto-updater, as a fresh start with nothing to do reports it.
  const autoUpdate = () => {
    const enabled = settings().auto_update_when_idle !== false;
    return { enabled, state: enabled ? 'idle' : 'off', version: null, last_error: null, retry_at: null, rejected_version: null };
  };
  const updaterSnapshot = () => ({ ...updateState, blocked_reason: updateBlockedReason(), auto: autoUpdate(), completed: null });

  const handlers = {
    ping: () => ({ version, ok: true }),
    status: () => snapshot(),
    'settings.get': () => ({ ...settings() }),
    'settings.set': given => {
      const values = given?.values;
      const next = checkSettings(settings(), values);
      if (appState() !== 'idle' && SENSITIVE.some(key => key in values && JSON.stringify(next[key]) !== JSON.stringify(settings()[key]))) {
        refuse('AppError', 'settings change is unavailable while capture or transcription is active');
      }
      setSettings(next);
      pushStatus();
      return { ...next };
    },
    command: given => {
      const kind = given?.kind;
      if (!KINDS.has(kind)) refuse('AppError', 'unknown command kind');
      // app_service.py:425: a payload is an object or null.
      if (given.payload != null && (typeof given.payload !== 'object' || Array.isArray(given.payload))) refuse('AppError', 'payload must be an object or null');
      if (['start_capture', 'ingest_paths'].includes(kind) && !settings().consent_accepted) refuse('AppError', 'consent must be accepted before capture or ingest');
      if (kind === 'start_capture' && !['mic', 'omi'].includes(given.payload?.source)) refuse('AppError', "start_capture requires source 'mic' or 'omi'");
      return { command_id: enqueue(kind, given.payload ?? null) };
    },
    'command.result': given => ({ ...(commands.get(given?.id) ?? refuse('AppError', 'command not found')) }),
    'device.claim': () => {
      if (!settings().consent_accepted) refuse('AppError', 'consent must be accepted before claiming a device');
      if (capturing()) refuse('AppError', 'stop capture before claiming a device');
      push('claim_progress', { phase: 'scanning' });
      schedule(() => {
        push('claim_progress', { phase: 'failed', reason: 'not_found' });
        push('event', { id: nextEvent++, kind: 'device_claim_failed', payload: { error: 'no pendant answered the scan' }, created_at: `${today} 15:40:05` });
      }, 50);
      return { started: true };
    },
    'device.rename': given => {
      if (given?.device_id !== pendant.address) refuse('AppError', 'the paired device changed; reopen Rename and try again');
      const nickname = typeof given.name === 'string' && given.name.trim() ? given.name.trim() : null;
      return { name: nickname ?? 'Omi', nickname };
    },
    'device.recognise.scan': () => ({ started: true }),
    'device.recognise.check': () => ({ started: true }),
    'device.recognise.forget': () => ({ forgotten: false }),
    'device.recognise.dismiss': () => ({ ok: true }),
    'device.empty.start': () => ({ started: false, reason: 'not_connected' }),
    'device.empty.prepare': () => ({ started: false, reason: 'not_connected' }),
    'device.empty.confirm': () => ({ started: false, reason: 'not_connected' }),
    'device.empty.cancel': () => ({ ok: false, reason: 'no_run' }),
    'device.empty.dismiss': () => ({ ok: true }),
    health: () => ({ checks: [
      { id: 'disk', status: 'ok', detail: `${flags.has('low-disk') ? 3_200_000_000 : 182_000_000_000} bytes free` },
      { id: 'permissions', status: 'ok', detail: '/fake-core/home' },
      { id: 'dependency:sqlite3', status: 'ok', detail: 'available' },
      { id: 'dependency:sounddevice', status: 'ok', detail: 'available' },
      { id: 'audio-decoder', status: 'ok', detail: '/fake-core/bin/ffmpeg' },
      modelCheck(),
      { id: 'supervisor', status: 'ok', detail: 'running' },
      { id: 'worker', status: flags.has('transcription-stopped') ? 'error' : 'ok', detail: flags.has('transcription-stopped') ? 'exited (-11); see /fake-core/home/logs/worker.log' : 'running' },
      { id: 'consent', status: settings().consent_accepted ? 'ok' : 'warning', detail: settings().consent_accepted ? 'consent accepted' : 'onboarding consent required' },
    ] }),
    shutdown: () => { schedule(() => library.stop(), 0); return { ok: true }; },
    'models.list': () => ({ folder: '/fake-core/models', models: MODELS.map(m => ({ ...m, notice: `${m.name}: licence ${m.licence}.`, ...status(m.id), downloaded: 0, job_id: downloads.get(m.id) ?? null })) }),
    'models.download': given => {
      const item = model(given);
      if (!downloads.has(item.id)) {
        downloads.set(item.id, jobs.submit('models.download', job => {
          for (const done of [item.size / 2, item.size]) job.progress({ model: item.id, done: Math.round(done), total: item.size });
          if (downloads.get(item.id) === job.id) downloads.delete(item.id);
          if (job.cancelled) return { id: item.id, cancelled: true };
          installed.add(item.id);
          if (item.id === 'parakeet-ultra-Q8_0') flags.delete('no-model');
          return status(item.id);
        }));
      }
      return { job_id: downloads.get(item.id) };
    },
    // models/service.py `cancel` (L33): the job leaves the model's current download at once, so a
    // Download straight after starts a new one; a job's end removes only its own entry.
    'models.cancel': given => {
      const id = model(given).id;
      const job = downloads.get(id);
      downloads.delete(id);
      return { cancelled: job !== undefined && jobs.cancel(job) };
    },
    // storage_service.py:56-66, :189, :193-207: `confirm` is true or false; a listing is kept
    // as this session's confirm, and a removal takes it once and must name exactly its paths.
    // An entry is a folder ("directory") or a link ("symlink", unlinked, counted as no bytes:
    // :137, :302-329). Removed entries are no longer listed.
    'models.remove_obsolete': given => {
      const values = given !== null && typeof given === 'object' && !Array.isArray(given) ? given : {};
      const confirm = 'confirm' in values ? values.confirm : false;
      if (typeof confirm !== 'boolean') refuse('ValueError', 'confirm must be true or false');
      const targets = OBSOLETE.filter(t => !obsolete.removed.has(t.path));
      if (!confirm) {
        obsolete.shown = targets;
        return { root: '/fake-core/hf', targets: targets.map(t => ({ ...t })), total_bytes: targets.reduce((n, t) => n + t.bytes, 0) };
      }
      if (!Array.isArray(values.targets) || !values.targets.every(t => typeof t === 'string')) refuse('ValueError', 'a confirmed removal needs targets: the paths the confirm listed');
      const shown = obsolete.shown;
      obsolete.shown = null;
      if (!shown) refuse('ObsoleteRefused', 'nothing was confirmed in this session; nothing was removed (ask again and confirm the list)');
      if (JSON.stringify([...values.targets].sort()) !== JSON.stringify(shown.map(t => t.path).sort())) refuse('ObsoleteRefused', 'the paths given are not the ones the confirm lists; nothing was removed (ask again and confirm the new list)');
      for (const t of shown) obsolete.removed.add(t.path);
      return { root: '/fake-core/hf', removed: shown.map(t => t.path), freed_bytes: shown.reduce((n, t) => n + t.bytes, 0) };
    },
    'storage.usage': () => {
      const free = flags.has('low-disk') ? 3.2 * GB : 182 * GB;
      return { kept: { bytes: 96_000_000, files: 14 }, clips: { bytes: 1_200_000, files: 18 }, before_upgrade: { bytes: 2_300_000_000, files: 41 },
        disk: { free_bytes: free, total_bytes: 494 * GB, floor_gb: settings().disk_free_floor_gb, low: free < settings().disk_free_floor_gb * GB } };
    },
    'processes.restart_worker': given => {
      // worker_restart_service.py:31-32: params none or an empty object, nothing else.
      const none = given == null || (typeof given === 'object' && !Array.isArray(given) && !Object.keys(given).length);
      if (!none) refuse('ValueError', 'processes.restart_worker takes no params');
      if (!settings().consent_accepted) refuse('ValueError', 'consent must be accepted before transcription starts');
      const started = flags.delete('transcription-stopped');
      pushStatus();
      return { started };
    },
    'usb.resolve_volume': given => {
      const path = given?.path;
      if (typeof path !== 'string' || !path.trim()) refuse('UsbError', 'path must be a non-empty string');
      if (!path.startsWith('/Volumes/')) refuse('UsbError', 'Choose a folder on a connected USB recorder under /Volumes');
      const parts = path.slice('/Volumes/'.length).split('/').filter(Boolean);
      const label = parts[0] || 'USB Recorder';
      return { volume_uuid: `FAKE-UUID-${label.toUpperCase().replace(/[^A-Z0-9]+/g, '-')}`, label, subpath: parts.slice(1).join('/'), mount_path: `/Volumes/${label}` };
    },
    'usb.status': () => ({
      recorders: (settings().usb_recorders ?? []).map(r => ({ ...r, mounted: true, mount_path: `/Volumes/${r.label}` })),
    }),
    'usb.eject': given => {
      const id = given?.volume_uuid;
      if (typeof id !== 'string' || !id.trim()) refuse('UsbError', 'volume_uuid must be a non-empty string');
      const found = (settings().usb_recorders ?? []).find(r => r.volume_uuid === id);
      if (!found) refuse('UsbError', 'This USB recorder is not registered in Escuchito');
      return { ejected: true, volume_uuid: id, label: found.label, mount_path: `/Volumes/${found.label}` };
    },
    'device.pendants.list': () => ({
      pendants: [{ address: pendant.address, name: 'Omi', nickname: pendant.name, display_name: pendant.name, adapter_id: 'omi', active: true, paired_at: stamp, last_used_at: stamp, model_number: 'Omi CV 1', firmware_revision: '3.0.19' }],
      active_id: pendant.address,
    }),
    'device.pendants.switch': given => {
      if (typeof given?.device_id !== 'string' || !given.device_id.trim()) refuse('PendantError', 'device_id must be a non-empty string');
      if (capturing()) refuse('PendantError', 'stop capture before switching wearables');
      return { switched: true, active_id: given.device_id, pendants: [{ address: given.device_id, name: 'Omi', nickname: pendant.name, display_name: pendant.name, adapter_id: 'omi', active: true }] };
    },
    'device.pendants.forget': given => {
      if (typeof given?.device_id !== 'string' || !given.device_id.trim()) refuse('PendantError', 'device_id must be a non-empty string');
      if (capturing()) refuse('PendantError', 'stop capture before switching wearables');
      return { forgotten: true, active_id: null, pendants: [] };
    },
    'device.claim.confirm': given => {
      if (typeof given?.confirm !== 'boolean') refuse('PendantError', 'confirm must be true or false');
      if (given.token != null && typeof given.token !== 'string') refuse('PendantError', 'token must be a string');
      return { accepted: true, confirm: given.confirm };
    },
    'updater.status': () => updaterSnapshot(),
    'updater.check': given => {
      const userInitiated = given?.user_initiated ?? true;
      const jobId = jobs.submit('updater.check', () => {
        updateState = { ...updateState, state: userInitiated ? 'up_to_date' : 'idle', last_checked_at: stamp, error: null, check_job_id: null };
        return updaterSnapshot();
      });
      updateState = { ...updateState, check_job_id: jobId };
      return { started: true, job_id: jobId };
    },
    'updater.install': given => {
      const blocked = updateBlockedReason();
      if (blocked) refuse('UpdateError', blocked);
      if (!updateState.available) refuse('UpdateError', 'No verified update is available. Check for updates first.');
      if (given?.version && given.version !== updateState.available.version) refuse('UpdateError', 'Available update version changed; refresh and try again.');
      const target = updateState.available;
      const jobId = jobs.submit('updater.install', job => {
        job.progress({ stage: 'downloading', version: target.version, done: Math.round(target.size_bytes / 2), total: target.size_bytes });
        if (job.cancelled) return { cancelled: true, version: target.version };
        job.progress({ stage: 'verifying', version: target.version, done: target.size_bytes, total: target.size_bytes });
        job.progress({ stage: 'installing', version: target.version, done: target.size_bytes, total: target.size_bytes });
        updateState = { ...updateState, state: 'installing', install_job_id: null };
        return { ready_to_quit: true, version: target.version };
      });
      updateState = { ...updateState, state: 'downloading', install_job_id: jobId };
      return { job_id: jobId, version: target.version };
    },
    'updater.cancel': () => {
      const id = updateState.install_job_id;
      updateState = { ...updateState, install_job_id: null };
      return { cancelled: id != null && jobs.cancel(id) };
    },
  };

  return {
    handlers,
    enqueue,
    attach(parts) { library = parts; },
    // A forced state changed: tell the front end as the core would.
    changed(name) {
      if (['recording', 'paused', 'transcribing', 'transcription-stopped', 'onboarding', 'trash-error'].includes(name)) {
        if (name === 'onboarding') setSettings({ ...settings(), onboarding_complete: !flags.has('onboarding'), consent_accepted: !flags.has('onboarding') });
        pushStatus();
      }
    },
  };
}
