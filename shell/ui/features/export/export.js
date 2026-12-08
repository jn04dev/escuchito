// The export sheet (L18, UI-8): Markdown or plain text, speaker names and timestamps on or off,
// for the open recording or a multi-selection, then where the files went. The name and
// arguments below are L16's contract (plan 6.3):
//
//   openExportSheet(app, ids)   the reader (its one recording) and the library (a selection)
//                               open it; it runs `export.write` as a job (job_progress)
//
// Markdown is the full record (the published file with speaker names added, so its front
// matter, marker lines and notes of withheld or failed audio stay); plain text is the reading
// copy (the title, the date and the turns, with timestamps on or off). Names are on or off in
// both; timestamps are for plain text only, as a Markdown line carries its own times. The core
// writes one file per recording into the export folder and never over a file (SAT-18).
// Nothing is exported without this action. The sheet keeps the last choices while the app
// runs. When the job ends the sheet shows each file written, with Show in Finder, and each
// recording the core would not export with its reason in the app's language, from the code
// the core gives beside its English words (L13 deferred row 10); a file written unchanged
// because its published file no longer matches the store says that its names were left out
// (`names_left_out`, L13 deferred row 17). If the sheet was closed first, a toast says how
// it went.

let last = { format: 'markdown', names: true, timestamps: true };

const fileName = path => String(path).split('/').pop();

function reasonOf(code, t) {
  switch (code) {
    case 'deleted': return t('failedDeleted');
    case 'not_found': return t('failedNotFound');
    case 'no_transcript': return t('failedNoTranscript');
    case 'unreadable': return t('failedUnreadable');
    case 'write_failed': return t('failedWrite');
    default: return t('failedOther');
  }
}

export function openExportSheet(app, ids) {
  const list = [...new Set(ids ?? [])];
  if (!list.length) return null;
  const t = app.i18n.forModule('export');
  const { h } = app;
  const choice = { ...last };
  let open = true;
  let jobId = null;
  let stop = () => {};

  const radio = (value, name, hint) => {
    const input = h('input', { type: 'radio', name: 'export-format', value });
    input.value = value;
    input.checked = choice.format === value;
    return [input, h('label', { class: 'export-format' }, input, h('span', { class: 'export-format-words' },
      h('span', { class: 'export-format-name' }, name), h('span', { class: 'export-format-hint' }, hint)))];
  };
  const box = (name, checked) => { const input = h('input', { type: 'checkbox', name }); input.checked = checked; return input; };
  const [markdown, markdownLabel] = radio('markdown', t('markdown'), t('markdownHint'));
  const [text, textLabel] = radio('text', t('text'), t('textHint'));
  const names = box('export-names', choice.names);
  const times = box('export-times', choice.timestamps);
  const folder = app.state.settings()?.transcripts_dir;
  const progress = h('p', { class: 'export-progress', role: 'status', hidden: true });
  const result = h('div', { class: 'export-result', hidden: true });
  const choices = h('div', { class: 'export-choices' },
    h('fieldset', { class: 'export-formats' }, h('legend', {}, t('format')), markdownLabel, textLabel),
    h('label', { class: 'export-option' }, names, h('span', {}, t('names'))),
    h('label', { class: 'export-option' }, times, h('span', {}, t('timestamps')), h('span', { class: 'export-option-hint' }, t('timestampsHint'))),
    folder ? h('p', { class: 'export-folder' }, t('folder', { folder })) : null);

  const sync = () => {
    times.disabled = choice.format !== 'text';
    last = { ...choice };
  };
  for (const input of [markdown, text]) {
    input.addEventListener('change', () => {
      if (!input.checked) return;
      choice.format = input.value;
      for (const other of [markdown, text]) other.checked = other === input;
      sync();
    });
  }
  names.addEventListener('change', () => { choice.names = names.checked; sync(); });
  times.addEventListener('change', () => { choice.timestamps = times.checked; sync(); });
  sync();

  const sheet = app.sheet({
    title: list.length === 1 ? t('exportOne') : t('exportMany', { count: list.length }),
    body: () => [choices, progress, result],
    actions: [{ id: 'close', label: t('cancel') }, { id: 'export', label: t('export'), kind: 'primary' }],
    onAction: action => { if (action === 'export') { start(); return false; } return undefined; },
    onClose: () => { open = false; },
  });
  const exportButton = sheet.element.querySelector('[data-action="export"]');
  const closeButton = sheet.element.querySelector('[data-action="close"]');

  function busy(on) {
    for (const input of [markdown, text, names, times]) input.disabled = on;
    if (!on) sync();
    exportButton.disabled = on;
  }

  async function start() {
    busy(true);
    progress.hidden = false;
    progress.textContent = t('exporting', { done: 0, total: list.length });
    const early = [];
    stop = app.on('job_progress', job => {
      if (jobId === null) early.push(job);
      else if (job?.job_id === jobId) heard(job);
    });
    try {
      ({ job_id: jobId } = await app.call('export.write', { ids: list, format: choice.format, names: choice.names, timestamps: choice.timestamps }));
    } catch {
      stop();
      progress.hidden = true;
      busy(false);
      return;
    }
    for (const job of early.filter(one => one?.job_id === jobId)) heard(job);
  }

  function heard(job) {
    if (job.state === 'running') {
      const { done = 0, total = list.length } = job.progress ?? {};
      progress.textContent = t('exporting', { done, total });
      return;
    }
    stop();
    ended(job);
  }

  async function ended(job) {
    const files = job.state === 'done' ? job.result?.files ?? [] : [];
    const failed = job.state === 'done' ? job.result?.failed ?? [] : [];
    const where = job.result?.folder ?? folder ?? '';
    const saved = job.state === 'cancelled' ? t('exportCancelled') : job.state !== 'done' ? t('exportFailed')
      : files.length === 0 ? t('savedNone') : files.length === 1 ? t('savedOne', { folder: where }) : t('savedMany', { count: files.length, folder: where });
    if (!open) {
      const more = failed.length ? ` ${failed.length === 1 ? t('notExportedOneShort') : t('notExportedManyShort', { count: failed.length })}` : '';
      app.toast(`${saved}${more}`, { kind: job.state === 'done' && files.length && !failed.length ? 'info' : 'error' });
      return;
    }
    const titles = await Promise.all(failed.map(one => app.rpc.call('library.recording', { id: one.id }).then(r => r.title, () => null)));
    const reveal = files.length ? h('button', { type: 'button', class: 'button export-reveal' }, t('reveal')) : null;
    reveal?.addEventListener('click', () => app.rpc.native('reveal_path', { path: files[0].path }).catch(() => app.toast(t('revealFailed'), { kind: 'error' })));
    progress.hidden = true;
    result.hidden = false;
    result.replaceChildren(...[
      h('p', { class: 'export-saved' }, saved),
      files.length ? h('ul', { class: 'export-files' }, files.map(file => h('li', {},
        file.names_left_out ? `${fileName(file.path)}: ${t('namesLeftOut')}` : fileName(file.path)))) : null,
      reveal,
      failed.length ? [h('p', { class: 'export-failed' }, failed.length === 1 ? t('notExportedOne') : t('notExportedMany', { count: failed.length })),
        h('ul', { class: 'export-failures' }, failed.map((one, at) => h('li', {}, `${titles[at] ?? t('aRecording')}: ${reasonOf(one.code, t)}`)))] : null,
    ].flat().filter(Boolean));
    exportButton.hidden = true;
    closeButton.textContent = t('done');
  }

  return sheet;
}
