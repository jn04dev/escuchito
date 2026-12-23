// The catalogue's models (MOD-4 to MOD-7): the Transcription section and first-run setup's
// model step both show this list. Each model says whether it is installed and where it was
// found (Escuchito's own folder, or the shared Hugging Face cache, read only: MOD-3), or why the
// core refused the file it found (SAT-7), with its size and licence. There is no picker (C6).
// Two models label who speaks when: Nemotron 3 (kind `diarization`) is marked Recommended, and
// while only the backup is installed its row says that the backup does the work.
//
// A download starts only from the user (MOD-5): Download opens a sheet with the model's licence
// notice (PKG-3, SAT-30) and, under it, the licence text the app ships for it (the files the
// Licences screen's index lists for the model, read as that screen reads them; CAM++'s Apache
// text among them), and only its Download starts `models.download`. The job reports
// through `job_progress` (its `progress.model` names the model): the row shows a bar, the share
// and the bytes, and Cancel (`models.cancel`; refused once the core has begun to put the file
// in place). A download already running when the list opens is found by `models.list`'s
// `job_id`; one that stopped part way shows what is kept (`downloaded`) and resumes. When a job
// ends the list is asked again; a failed one keeps its reason beside the model.
import { reasonOf } from './form.js';
import { bytes, percent } from './format.js';
import { svgIcon } from '../../ui/dom.js';
import { licenceFile, modelLicenceFiles } from './licences.js';

const FINISHED = new Set(['done', 'failed', 'cancelled']);

export function mountModels(host, ctx) {
  const { app, t, h, doc } = ctx;
  const locale = app.i18n.locale();
  const list = h('ul', { class: 'models' });
  const folder = h('p', { class: 'models-folder setting-help' });
  host.append(folder, list);

  let answer = null;            // models.list's last answer
  const jobs = new Map();       // model id to { job_id, done, total, cancel: null | 'asked' | 'late', early }
  const failures = new Map();   // model id to the reason its last download failed
  // Job id to the push that ended it, for a job heard to end before its download's answer came;
  // that answer takes it out again.
  const ended = new Map();
  let alive = true;

  const kind = model => (model.kind === 'speech' ? t('kindSpeech') : model.kind === 'diarization' ? t('kindDiarization') : model.kind === 'segmentation' ? t('kindSegmentation') : t('kindVoiceprint'));

  const recommended = model => model.kind === 'diarization';
  const backup = () => answer.models.some(model => model.kind === 'segmentation' && model.installed);

  function stateLine(model) {
    const job = jobs.get(model.id);
    if (job) {
      if (job.cancel === 'late') return h('p', { class: 'model-state' }, t('modelCancelLate'));
      const total = job.total || model.size;
      return h('div', { class: 'model-progress' },
        h('progress', { max: String(total), value: String(job.done ?? 0), 'aria-label': t('modelProgress', { name: model.name }) }),
        h('p', { class: 'model-state' }, job.cancel === 'asked' ? t('modelCancelling')
          : t('modelDownloading', { percent: percent(job.done ?? 0, total, locale), done: bytes(job.done ?? 0, locale), total: bytes(total, locale) })));
    }
    if (model.installed) {
      return h('div', { class: 'model-state model-installed' },
        h('p', { class: 'model-state-line' }, app.icon('check'), h('span', { class: 'model-state-text' }, model.where === 'shared cache' ? t('modelShared') : t('modelInApp'))),
        model.path ? h('p', { class: 'model-path' }, model.path) : null);
    }
    const lines = [];
    if (model.problem) lines.push(h('p', { class: 'model-state model-problem' }, app.icon('warning'), h('span', { class: 'model-state-text' }, t('modelRefused', { problem: model.problem }))));
    else lines.push(h('p', { class: 'model-state' }, recommended(model) && backup() ? t('modelRecommendedMissing') : t('modelNotInstalled')));
    if (failures.has(model.id)) lines.push(h('p', { class: 'model-state model-problem' }, t('modelFailed', { reason: failures.get(model.id) })));
    if (model.downloaded > 0) lines.push(h('p', { class: 'model-state' }, t('modelPartial', { done: bytes(model.downloaded, locale), total: bytes(model.size, locale) })));
    return lines;
  }

  function action(model) {
    const job = jobs.get(model.id);
    if (job) {
      return job.cancel ? null : h('button', { type: 'button', class: 'button', dataset: { action: 'model-cancel' }, on: { click: () => cancel(model) } }, t('modelCancel'));
    }
    if (model.installed) return null;
    const label = model.problem ? t('modelDownloadAgain') : model.downloaded > 0 ? t('modelResume') : t('modelDownload');
    return h('button', { type: 'button', class: 'button button-primary', dataset: { action: 'model-download' }, on: { click: () => confirmDownload(model) } },
      svgIcon(doc, 'download'), label);
  }

  function draw() {
    if (!answer) return;
    folder.replaceChildren(t('modelsFolder', { folder: answer.folder }));
    list.replaceChildren(...answer.models.map(model => h('li', { class: 'model', dataset: { model: model.id } },
      h('div', { class: 'model-head' },
        h('div', { class: 'model-title' }, h('p', { class: 'model-name' }, model.name, recommended(model) ? h('span', { class: 'model-recommended' }, t('modelRecommended')) : null),
          h('p', { class: 'model-facts' }, t('modelFacts', { kind: kind(model), size: bytes(model.size, locale), licence: model.licence }))),
        action(model)),
      stateLine(model))));
  }

  async function load() {
    let next;
    try {
      next = await app.call('models.list');
    } catch {
      return;   // the shell shows the refusal or the stopped core
    }
    if (!alive) return;
    answer = next;
    for (const model of answer.models) {
      if (model.job_id != null && !jobs.has(model.id)) jobs.set(model.id, { job_id: model.job_id, done: model.downloaded, total: model.size, cancel: null });
    }
    draw();
  }

  // The shipped licence text, under the notice once read; if it cannot be read, where it is.
  async function showLicenceText(box, model) {
    let files;
    try {
      files = await modelLicenceFiles(model.id);
    } catch {
      if (alive) box.replaceChildren(h('p', { class: 'setting-help' }, t('downloadLicenceUnreadable')));
      return;
    }
    if (alive && files.length) box.replaceChildren(h('p', { class: 'setting-help' }, t('downloadLicenceText')), ...files.map(file => licenceFile(h, file.path, file.text)));
  }

  function confirmDownload(model) {
    const texts = h('div', { class: 'licence-files' });
    app.sheet({
      title: t('downloadTitle', { name: model.name }),
      body: ({ h: make }) => make('div', { class: 'settings-sheet' },
        make('p', {}, t('downloadWhere', { size: bytes(model.size, locale), folder: answer.folder })),
        make('p', { class: 'setting-help' }, t('downloadLicence', { licence: model.licence })),
        make('pre', { class: 'licence-text', tabindex: '0' }, model.notice ?? ''),
        texts),
      actions: [{ id: 'cancel', label: t('cancel') }, { id: 'download', label: t('modelDownload'), kind: 'primary' }],
      onAction: id => { if (id === 'download') start(model); },
    });
    showLicenceText(texts, model);
  }

  async function start(model) {
    failures.delete(model.id);
    try {
      const { job_id: jobId } = await app.call('models.download', { id: model.id });
      if (!alive) return;
      if (ended.has(jobId)) {   // its end was heard first, and the list asked again
        const end = ended.get(jobId);
        ended.delete(jobId);
        if (end.state === 'failed') failures.set(model.id, reasonOf(end.error));
        draw();
        return;
      }
      const job = jobs.get(model.id);
      if (job) job.early = false;
      else jobs.set(model.id, { job_id: jobId, done: model.downloaded ?? 0, total: model.size, cancel: null, early: false });
      draw();
    } catch { /* the shell's toast says why */ }
  }

  async function cancel(model) {
    const job = jobs.get(model.id);
    if (!job) return;
    job.cancel = 'asked';
    draw();
    try {
      const { cancelled } = await app.call('models.cancel', { id: model.id });
      if (!cancelled) job.cancel = 'late';
    } catch {
      job.cancel = null;
    }
    if (alive) draw();
  }

  function heard(push) {
    if (push?.kind !== 'models.download') return;
    const id = push.progress?.model ?? [...jobs].find(([, job]) => job.job_id === push.job_id)?.[0];
    // A push can overtake the answer to the call that started its job (they travel apart).
    if (id && !jobs.has(id) && push.state === 'running' && answer?.models.some(model => model.id === id)) {
      jobs.set(id, { job_id: push.job_id, done: 0, total: 0, cancel: null, early: true });
    }
    const job = id && jobs.get(id);
    if (!job) {
      if (FINISHED.has(push.state)) { ended.set(push.job_id, push); load(); }
      return;
    }
    job.job_id = push.job_id;
    if (push.state === 'running') {
      if (typeof push.progress?.done === 'number') job.done = push.progress.done;
      if (typeof push.progress?.total === 'number') job.total = push.progress.total;
      draw();
      return;
    }
    if (!FINISHED.has(push.state)) return;
    if (job.early) ended.set(push.job_id, push);
    jobs.delete(id);
    const model = answer?.models.find(one => one.id === id);
    if (push.state === 'failed') failures.set(id, reasonOf(push.error));
    if (push.state === 'done' && model) app.toast(t('modelDone', { name: model.name }));
    draw();
    load();
  }

  const off = app.on('job_progress', heard);
  load();
  return {
    unmount() {
      alive = false;
      off();
      host.replaceChildren();
    },
  };
}
