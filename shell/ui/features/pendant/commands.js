// A command of the core (`command`, then its row in `commands`) followed to its end, as
// 0.2.10 followed a capture command and Check device (app.js `captureCommand`, `checkDevice`):
// queued, then done when its row has `done_at`, within 30 seconds. The end is heard from the
// `command_result` push, with `command.result` asked every half second as well, since a push
// can be missed while the window was busy.
//
// `run(kind, payload)` resolves to the done row, whatever its result; the caller reads it with
// `succeeded(row)`. It rejects with a CoreError when the core refuses the command (the shell
// shows that refusal, W33), or with a PendingCommand after 30 seconds.
const WAIT_MS = 30_000;
const POLL_MS = 500;
const KEPT = 50;

// The shell already shows a failed command's result as an error toast (shell.js FAILED_RESULT,
// as 0.2.10 did); a result it does not report (`blocked: ...` from the storage guard, L16
// deferred row 18) is the feature's to show.
export const SHELL_REPORTS = /^(failed|error|exception|rejected)/i;
export const succeeded = row => /^ok(?::|$)/i.test(String(row?.result ?? ''));

export class PendingCommand extends Error {
  constructor(kind) {
    super(`the ${kind} command is still pending`);
    this.name = 'PendingCommand';
  }
}

export function createCommands(app) {
  const done = new Map();
  const waiting = new Map();
  app.on('command_result', row => {
    if (!Number.isInteger(row?.id) || !row.done_at) return;
    done.set(row.id, row);
    if (done.size > KEPT) done.delete(done.keys().next().value);
    waiting.get(row.id)?.(row);
  });

  function follow(id, kind) {
    return new Promise((resolve, reject) => {
      const deadline = Date.now() + WAIT_MS;
      let timer = null;
      const end = (fn, value) => { clearTimeout(timer); waiting.delete(id); fn(value); };
      waiting.set(id, row => end(resolve, row));
      const poll = async () => {
        if (!waiting.has(id)) return;
        const kept = done.get(id);
        if (kept) return end(resolve, kept);
        const row = await app.rpc.call('command.result', { id }).catch(() => null);
        if (!waiting.has(id)) return;
        if (row?.done_at) return end(resolve, row);
        if (Date.now() >= deadline) return end(reject, new PendingCommand(kind));
        timer = setTimeout(poll, POLL_MS);
      };
      poll();
    });
  }

  return {
    async run(kind, payload = null) {
      const queued = await app.call('command', { kind, payload });
      if (!Number.isInteger(queued?.command_id)) throw new PendingCommand(kind);
      return follow(queued.command_id, kind);
    },
  };
}
