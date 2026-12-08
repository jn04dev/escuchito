// The pendant's side of the fake core (L21): a wrapper over a fake core (fake-core.js) that
// places the pendant's state as the core's `status` carries it (app_service.py `_snapshot`,
// :246-360: `device`, `recognition`, `recognised_devices`, `empty`, `processes`, and the
// capture `state` and `session`), answers the device methods a test chooses, and sends the
// pushes the pendant's side of the core sends (`event`, `claim_progress`). No pendant, no
// Bluetooth and no audio: every value is made up.
//
//   const core = withPendant(createFakeCore(), { state: { device: { claimed: false } } });
//   core.pendant.set({ device: { presence: 'away' } });   // place it, and push a status
//   core.pendant.push('event', { kind: 'failover_offer', payload: { dead_segment_id: 7 } });
//   core.pendant.answer('device.claim', () => refusal('AppError', 'stop capture first'));
//   core.pendant.calls                                     // every call, [method, params]
//
// What is placed lies over the fake core's own status: `device`, `processes` and `session`
// field by field (a placed `session: null` ends it), anything else whole. Everything the
// pendant feature does not place (the library, settings, the commands' effect on `state`)
// stays the fake core's. Its pushes reach the subscribers at once, in the order sent.
import { FakeRpcError } from './fake-core.js';

const FIELDWISE = new Set(['device', 'processes', 'session']);

// A refusal as the core's server writes it ("<Kind>: <why>", code -32603).
export function refusal(kind, why) {
  return new FakeRpcError(-32603, `${kind}: ${why}`);
}

export function overlay(snapshot, placed) {
  const out = { ...snapshot };
  for (const [key, value] of Object.entries(placed)) {
    const base = out[key];
    out[key] = FIELDWISE.has(key) && value && base && typeof value === 'object' && typeof base === 'object' ? { ...base, ...value } : value;
  }
  return structuredClone(out);
}

function layer(placed, more) {
  const out = { ...placed };
  for (const [key, value] of Object.entries(more)) {
    out[key] = FIELDWISE.has(key) && value && out[key] && typeof value === 'object' ? { ...out[key], ...value } : value;
  }
  return out;
}

export function withPendant(core, { state = {}, answers = {} } = {}) {
  let placed = structuredClone(state);
  const answer = { ...answers };
  const calls = [];
  const own = new Map();
  const hear = (name, payload) => { for (const fn of [...(own.get(name) ?? [])]) fn(structuredClone(payload)); };

  async function call(method, params = null) {
    calls.push([method, params === null ? null : structuredClone(params)]);
    if (Object.hasOwn(answer, method)) {
      if (core.isStopped()) return core.call(method, params);
      return structuredClone(await answer[method](params, { placed, push }));
    }
    const result = await core.call(method, params);
    return method === 'status' ? overlay(result, placed) : result;
  }

  function push(name, payload) {
    if (!core.isStopped()) hear(name, payload);
  }

  return {
    ...core,
    call,
    on(name, fn) {
      if (!own.has(name)) {
        own.set(name, new Set());
        core.on(name, payload => hear(name, name === 'status' ? overlay(payload, placed) : payload));
      }
      own.get(name).add(fn);
      return () => own.get(name).delete(fn);
    },
    pendant: {
      calls,
      placed: () => structuredClone(placed),
      // Place more of the pendant's state (over what is placed) and push the new status.
      async set(more) {
        placed = layer(placed, more);
        if (!core.isStopped()) push('status', overlay(await core.call('status'), placed));
      },
      push,
      answer(method, fn) { answer[method] = fn; },
    },
  };
}
