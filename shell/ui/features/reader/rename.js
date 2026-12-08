// Rename a recording (UI-12), with 0.2.10's behaviour: the core's `rename_session` command,
// which renames the recording and its published file and refuses a name taken by another file
// (pipeline/titling.py `rename_session`). The sheet holds the title shown, selected, so typing
// replaces it; a blank title is not sent, and the title is sent trimmed. The command runs on the
// worker: the reader shows the new title when the core says the library changed, and "Renamed"
// when the command's result comes back done; a failed result is the shell's error toast.

export function openRenameSheet(app, t, { id, title }) {
  const field = app.h('input', { type: 'text', class: 'rename-field', autocomplete: 'off', spellcheck: 'false', 'aria-label': t('renameLabel') });
  field.value = title ?? '';
  const typed = () => field.value.trim();
  // A result can reach the window before the reply that names its command: keep those seen.
  // The worker writes a failure as "error: ..." and a success as anything else
  // (worker.py:190-193), which the shell's FAILED_RESULT rule also reads (features/shell).
  let commandId = null;
  const early = new Map();
  const finish = row => {
    stop();
    if (!/^(failed|error|exception|rejected)/i.test(String(row.result ?? ''))) app.toast(t('renamed'));
  };
  const stop = app.on('command_result', row => {
    if (commandId === null) early.set(row?.id, row);
    else if (row?.id === commandId) finish(row);
  });
  async function send(name) {
    try {
      ({ command_id: commandId } = await app.call('command', { kind: 'rename_session', payload: { session_id: id, title: name } }));
      if (early.has(commandId)) finish(early.get(commandId));
    } catch {
      stop();
    }
  }
  const sheet = app.sheet({
    title: t('renameTitle'),
    body: ({ h }) => [h('label', { class: 'rename' }, h('span', { class: 'rename-label' }, t('renameLabel')), field)],
    actions: [{ id: 'cancel', label: t('cancel') }, { id: 'save', label: t('save'), kind: 'primary' }],
    onAction: action => {
      if (action !== 'save') { stop(); return undefined; }
      if (!typed()) return false;
      send(typed());
      return undefined;
    },
    onClose: reason => { if (reason !== 'save') stop(); },
  });
  const save = sheet.element.querySelector('[data-action="save"]');
  const sync = () => { save.disabled = !typed(); };
  field.addEventListener('input', sync);
  field.addEventListener('keydown', event => {
    if (event.key !== 'Enter' || event.isComposing || save.disabled) return;
    event.preventDefault();
    save.click();
  });
  sync();
  field.select?.();
  return sheet;
}
