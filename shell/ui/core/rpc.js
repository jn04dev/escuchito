// The bridge to the core. The shell (`src-tauri/src/main.rs`) carries one Tauri command,
// `rpc`, to the core's read loop and answers with the core's result, or rejects with a
// plain string: the core's error message (`"<Kind>: <why>"`, a refusal, W33) or the shell's
// own words when the core is gone (W12). `call` turns every rejection into a `CoreError`
// whose `stopped` says which of the two it is.

// The shell's words for a core that is not there (`main.rs`: `spawn`, `call`, the reader
// thread), the start-up failures among them (no bundled core in a release build or a debug
// one). Anything else, a slow answer included, is the core answering "no". Every text of
// main.rs is placed by core/rpc-shell-words.test.mjs.
const STOPPED = [
  /^The transcription core (is not running|stopped)/,
  /^The bundled transcription core is missing/,
  /^Build the bundled core first/,
  /^Could not start transcription core/,
  /^Core is closed$/,
  /^Core stdout is unavailable$/,
];

export function isStoppedMessage(message) {
  return STOPPED.some(pattern => pattern.test(String(message)));
}

export class CoreError extends Error {
  constructor(message, { method = null, stopped = isStoppedMessage(message) } = {}) {
    super(message);
    this.name = 'CoreError';
    this.method = method;
    this.stopped = stopped;
  }
}

const messageOf = reason => String(reason?.message ?? reason ?? 'The core gave no answer');

export function createRpc(env) {
  const invoke = env?.__TAURI__?.core?.invoke;
  const send = async (command, args, method) => {
    if (typeof invoke !== 'function') throw new CoreError('The native bridge is not available', { method, stopped: true });
    try {
      return await invoke(command, args);
    } catch (reason) {
      throw new CoreError(messageOf(reason), { method });
    }
  };
  return {
    available: typeof invoke === 'function',
    // One method of spec appendix B; `params` is an object or null.
    call: (method, params = null) => send('rpc', { method, params }, method),
    // A command of the shell itself (pickers, reveal, windows), not of the core.
    native: (command, args) => send(command, args, null),
  };
}
