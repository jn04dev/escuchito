// The pendant's states for renders (L21's Proof U part b): `testing/fake.html?pendant=<name>`
// places one over the fake core (fake-pendant.js), and `PENDANT_EVENTS` holds the pushes a
// render sends once the window listens (`window.fakeCore.pendant.push('event', ...)`). Every
// value is made up; the payloads have the core's shapes (storage_guard.py, pipeline.py,
// failover.py). A recording's start is placed relative to now, so its timer reads sensibly.
import { withPendant } from './fake-pendant.js';

const SECOND = '0A4D7E21-93BC-4F60-8E12-7C5B9D3A6F11';
const READ_AT = '2026-11-20T15:31:00-07:00';
const UNPAIRED = { device: { claimed: false, id: null, name: null, nickname: null, advertised_name: null, battery: null, storage_files: null, pairing: { phase: 'idle' } },
  empty: { paired: null, recognised: {}, session: {} } };
const paired = run => ({ address: '0A1B2C3D-0000-4000-8000-00000000F00D', short_id: '0A1B2C3D', name: 'Test pendant', count: 12, count_read_at: READ_AT,
  last_import_at: '2026-11-20T14:05:00-07:00', link: 'link-1', reason: null, run });
const live = (state, ago) => ({ state, session: { id: 900, status: 'open', source: 'omi', duration_s: state === 'paused' ? 754 : 0,
  capture_started_at: new Date(Date.now() - ago * 1000).toISOString() } });
const sync = value => ({ device: { sync: { stale: false, updated_at: READ_AT, ...value } } });

export const PENDANT_SCENARIOS = Object.freeze({
  idle: () => ({ device: { storage_files: 2 }, empty: { paired: paired(null), recognised: {}, session: {} } }),
  recording: () => ({ ...live('recording', 754), device: { presence: 'capturing' } }),
  paused: () => live('paused', 0),
  unpaired: () => UNPAIRED,
  pairing: () => ({ ...UNPAIRED, device: { ...UNPAIRED.device, pairing: { phase: 'confirming' } } }),
  'pair-failed': () => ({ ...UNPAIRED, device: { ...UNPAIRED.device, pairing: { phase: 'failed', reason: 'not_found' } } }),
  stale: () => ({ device: { presence: 'away', battery_stale: true, storage_stale: true } }),
  importing: () => sync({ state: 'syncing', bytes_received: 2097152, waiting_files: 1 }),
  preparing: () => sync({ state: 'preparing' }),
  refused: () => sync({ state: 'unsupported', error: 'firmware_refused' }),
  'check-failed': () => sync({ state: 'error' }),
  emptying: () => ({ empty: { paired: paired({ state: 'running', deleted: 3, remaining: 9 }), recognised: {}, session: {} } }),
  'empty-off': () => ({ empty: { paired: { ...paired(null), reason: 'importing' }, recognised: {}, session: {} } }),
  'empty-ended': () => ({ empty: { paired: paired({ state: 'ended', outcome: 'stopped', reason: 'no_reply', advice: 'restart', deleted: 1, remaining: 11, delete_unanswered: true }), recognised: {}, session: {} } }),
  details: () => ({ device: { info: { firmware_revision: '3.0.19', hardware_revision: 'CV1', checked_at: '2026-11-20T14:46:00-07:00' },
    clock: { checked_at: 1795211160, verified: true, updated: false } }, empty: { paired: paired(null), recognised: {}, session: {} } }),
  recognised: () => ({
    recognition: { phase: 'choose', candidates: [{ address: SECOND, name: 'Omi', rssi: -55 }, { address: 'THIRD-OMI-0000', name: 'Omi', rssi: -80 }] },
    recognised_devices: [{ address: SECOND, name: 'Omi', added_at: READ_AT, last_error: null,
      check: { address: SECOND, name: 'Omi', firmware_revision: '3.0.19', hardware_revision: 'CV1', model_number: 'Omi CV 1', manufacturer: 'Made-up Maker',
        codec_id: 21, codec_name: 'opus-fs320', battery: 87, services: ['0000180a-0000-1000-8000-00805f9b34fb'], checked_at: READ_AT } }],
    empty: { paired: paired(null), recognised: { [SECOND]: { reason: null } }, session: { phase: 'idle' } },
  }),
});

const TIER_ES = { elevated: 'elevado', high: 'alto', critical: 'crítico', emergency: 'de emergencia', wedged: 'bloqueado' };
const guidance = (en, es, presentation) => ({ en, es, presentation, notification: 'must_notify_repeated' });
const pressure = (to, files, fill, presentation) => ({ id: 70, kind: 'device_storage_pressure', created_at: READ_AT, payload: {
  type: 'transition', from: 'normal', to, measured_tier: to, used_bytes: Math.round(fill * 5033164.8), capacity_bytes: 503316480, fill_percent: fill, file_count: files,
  guidance: guidance(`Storage is ${to}. Keep the device near this Mac while it syncs.`, `El almacenamiento está en nivel ${TIER_ES[to]}. Mantén el dispositivo cerca de esta Mac mientras se sincroniza.`, presentation),
  must_notify: true, terminal: to === 'wedged', sync_succeeded: to === 'wedged' ? false : null } });

export const PENDANT_EVENTS = Object.freeze({
  'pressure-elevated': pressure('elevated', 21, 12, 'badge'),
  'pressure-high': pressure('high', 31, 22, 'os_notification'),
  'pressure-critical': pressure('critical', 41, 30, 'foreground_dialog'),
  'pressure-emergency': pressure('emergency', 47, 30, 'foreground_dialog'),
  'pressure-wedged': pressure('wedged', 99, 99, 'foreground_dialog_terminal'),
  degraded: { id: 72, kind: 'device_storage_health', created_at: READ_AT, payload: { from: 'healthy', to: 'degraded', retry_allowed: false, terminal: false, sync_succeeded: null,
    guidance: { ...guidance('Storage is below the pressure thresholds.', 'El almacenamiento está por debajo de los umbrales.', 'status'),
      degraded: { en: 'A device command timed out and its API is latched busy. Automatic retries are blocked.', es: 'Un comando del dispositivo agotó el tiempo. Los reintentos automáticos están bloqueados.' } } } },
  'stale-notice': { id: 73, kind: 'device_storage_staleness', created_at: READ_AT, payload: { from: 'fresh', to: 'notice', age_hours: 25.2, reasons: ['unseen'],
    projected_fill_percent: 38, projected_file_count: 24, projected_tier: 'elevated', projection_assumes_worn: true, must_notify: true,
    guidance: { en: 'Bring the device near this Mac and allow sync to complete.', es: 'Acerca el dispositivo a esta Mac y permite que termine la sincronización.' } } },
  stranded: { id: 74, kind: 'stranded_pull', created_at: READ_AT, payload: { device_id: 'default', staged_bytes: 4096, expected_bytes: 65536, recoverable: true,
    en: 'A device recording was interrupted and could not be completed. 4096 of 65536 bytes were saved and the device copy is gone.',
    es: 'Una grabación del dispositivo se interrumpió y no pudo completarse. Se guardaron 4096 de 65536 bytes y la copia del dispositivo ya no existe.' } },
  failover: { id: 75, kind: 'failover_offer', created_at: READ_AT, payload: { session_id: 900, dead_segment_id: 77, dead_source: 'omi', grace_s: 25,
    grace_deadline: new Date(Date.now() + 600_000).toISOString() } },
  duplicate: { id: 76, kind: 'duplicate_ingest', created_at: READ_AT, payload: { sha256: 'ab'.repeat(32), original_name: 'synthetic notes.wav' } },
});

// The fake core of a render's address, with `?pendant=<name>` placed over it.
export function pendantScenario(core, search) {
  const name = new URLSearchParams(search).get('pendant');
  const state = name && PENDANT_SCENARIOS[name];
  return withPendant(core, { state: state ? state() : {} });
}
