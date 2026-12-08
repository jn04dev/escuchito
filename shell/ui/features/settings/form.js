// What every section builds with: a setting's row, and its saver.
//
// UI-13: a valid change saves at once, with visible feedback (lesson L28: the pending and the
// failed shown, an unfinished edit kept). `createSaver(ctx, key, status, show)` sends a change
// to the core (`settings.set`) at once, one save at a time per setting: a change made while one
// is on its way waits and goes next, the latest values winning. Its `status` line reads
// "Saving…", then "Saved" or "Not saved: <the core's reason>" (the refusal is also the shell's
// error toast, W33). `show(settings)` puts the core's values in the controls: after a save,
// with the core's answer; after a refusal, and on every status (`sync`), with what the core
// holds; but never while a save of the setting is on its way, nor while the user has typed
// into it and not finished (`editing(true)`, or a value refused here before it is sent,
// `invalid(text)`). `onSaved(settings)` runs after each save the core took. A saver's state
// lives in the page's `ctx.kept`, so a save on its way when the language changes (and the page
// is drawn again) still reports on the new page.

// The server writes a refusal as "<Kind>: <why>"; the status line shows the why.
const KIND = /^[A-Z][A-Za-z]*: /;

export const reasonOf = error => String(error?.message ?? error ?? '').replace(KIND, '');

// A setting's row: its label (a <label> for a control, the legend of a group of them, or a
// plain title over an action),
// the control, its help and its status line. `group` makes the row a fieldset.
export function settingRow({ h }, { key, label, labelFor = null, group = false, help = null, control }) {
  const helpId = help ? `settings-help-${key}` : null;
  const status = h('p', { class: 'setting-status', role: 'status' });
  const title = group ? h('legend', { class: 'setting-label' }, label)
    : labelFor ? h('label', { class: 'setting-label', for: labelFor }, label) : h('p', { class: 'setting-label' }, label);
  const row = h(group ? 'fieldset' : 'div', { class: 'setting', dataset: { setting: key }, 'aria-describedby': group ? helpId : null },
    title, h('div', { class: 'setting-control' }, control),
    help ? h('p', { class: 'setting-help', id: helpId }, help) : null,
    status);
  return { row, status, helpId };
}

function draw(entry) {
  const { status, t, icon } = entry.view;
  const { state, reason, stopped } = entry.result;
  status.dataset.state = state ?? '';
  if (!state) { status.replaceChildren(); return; }
  const text = state === 'saving' ? t('saving')
    : state === 'saved' ? t('saved')
      : state === 'invalid' ? reason
        : stopped ? t('notSavedStopped') : t('notSaved', { reason });
  status.replaceChildren(...[state === 'saved' ? icon('check') : state === 'saving' ? null : icon('warning'), text].filter(Boolean));
}

export function createSaver(ctx, key, status, show, { onSaved = null } = {}) {
  const { app, kept } = ctx;
  const entry = kept.get(key) ?? { queued: null, running: false, editing: false, result: {} };
  kept.set(key, entry);
  entry.view = { status, show, onSaved, t: ctx.t, icon: ctx.icon };
  // Drawn again: the new control starts from the core's value, so an edit refused here is gone.
  entry.editing = false;
  if (entry.result.state === 'invalid') entry.result = {};
  const current = () => app.state.settings();
  const mark = result => { entry.result = result; draw(entry); };

  async function drain() {
    entry.running = true;
    mark({ state: 'saving' });
    let reply = null;
    let failure = null;
    while (entry.queued) {
      const values = entry.queued;
      entry.queued = null;
      try {
        reply = await app.call('settings.set', { values });
        failure = null;
      } catch (error) {
        failure = error;
      }
    }
    entry.running = false;
    // An edit begun while the save was on its way is newer than its answer: it keeps its field,
    // and a value refused here meanwhile keeps its mark.
    const draft = entry.editing;
    const refusedHere = entry.result.state === 'invalid';
    if (failure) {
      if (!refusedHere) mark({ state: 'failed', reason: reasonOf(failure), stopped: !!failure.stopped });
      if (!draft && current()) entry.view.show(current());
    } else {
      if (!refusedHere) mark({ state: 'saved' });
      if (!draft) entry.view.show(reply);
      entry.view.onSaved?.(reply);
    }
  }

  draw(entry);
  return {
    save(values) {
      entry.editing = false;
      // A value that passed the check here replaces the one refused here, and its mark.
      if (entry.result.state === 'invalid') mark({ state: 'saving' });
      entry.queued = { ...(entry.queued ?? {}), ...values };
      if (!entry.running) drain();
    },
    // A value refused here, before it is sent: the field keeps it, and the line says why.
    invalid(text) {
      entry.editing = true;
      mark({ state: 'invalid', reason: text });
    },
    editing(on) { entry.editing = on; },
    sync() {
      if (entry.running || entry.editing || !current()) return;
      entry.view.show(current());
    },
  };
}
