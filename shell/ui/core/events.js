// The core's pushes. The shell emits every frame the core sends without an id as the Tauri
// event `core-event`, whose payload is the frame `{ type: "event", event, payload }`; and
// emits `core-error` with a plain string when it reads a bad line or the core ends (W12).
//
// `on(name, fn)` subscribes to one of appendix B's six pushes, or to `core-error`, which
// arrives as `{ message, stopped }`. A subscriber that throws is logged and the others still
// hear the push.
import { isStoppedMessage } from './rpc.js';

export const PUSHES = Object.freeze(['status', 'event', 'command_result', 'claim_progress', 'library_changed', 'job_progress']);
export const CORE_ERROR = 'core-error';
const NAMES = new Set([...PUSHES, CORE_ERROR]);

export function createEvents(env) {
  const subscribers = new Map([...NAMES].map(name => [name, new Set()]));
  const unlisten = [];

  function emit(name, payload) {
    for (const subscriber of [...(subscribers.get(name) ?? [])]) {
      try {
        subscriber(payload);
      } catch (error) {
        env?.console?.error?.(`A ${name} subscriber failed`, error);
      }
    }
  }

  return {
    on(name, subscriber) {
      if (!NAMES.has(name)) throw new Error(`unknown push: ${name}`);
      subscribers.get(name).add(subscriber);
      return () => subscribers.get(name).delete(subscriber);
    },
    emit,
    // Resolves to false when there is no native bridge to listen to.
    async start() {
      const listen = env?.__TAURI__?.event?.listen;
      if (typeof listen !== 'function') return false;
      unlisten.push(await listen('core-event', event => {
        const frame = event?.payload ?? {};
        if (PUSHES.includes(frame.event)) emit(frame.event, frame.payload ?? null);
      }));
      unlisten.push(await listen('core-error', event => {
        const message = String(event?.payload ?? '');
        emit(CORE_ERROR, { message, stopped: isStoppedMessage(message) });
      }));
      return true;
    },
    stop() {
      for (const end of unlisten.splice(0)) end();
    },
  };
}
