// Health Check (UI-12; #/health, the three-dots menu): 0.2.10's page in the new layout. It asks
// the core's `health` and shows one row per check, in the core's order: a status (Ready, Needs
// attention, Unavailable), a plain name and what it checks, and a Details disclosure with the
// check's id and the core's own words (L28: plain names, accessible diagnostic disclosures). A
// row that is not Ready shows the core's words under its name instead, so they show once. The model row (`model`, checked
// against the catalogue in 1.0.0: W18) offers the download when it is not Ready (MOD-6), which
// opens the model's settings, where each model's notice is shown (PKG-3). Rows W17 to W21 of the
// warning table are these rows; W14 is the Recording service row.
//
//   renderHealth(host, app)   draws the page and asks the core; returns `{ unmount() }`

import { svgIcon } from '../../ui/dom.js';

// Each check's name and help (0.2.10's names, the model's changed). Every key is a quoted
// literal, so the lint checks it.
const WORDS = {
  disk: t => [t('healthDisk'), t('healthDiskHelp')],
  permissions: t => [t('healthPermissions'), t('healthPermissionsHelp')],
  'dependency:sqlite3': t => [t('healthDatabase'), t('healthDatabaseHelp')],
  'dependency:sounddevice': t => [t('healthMicrophone'), t('healthMicrophoneHelp')],
  'audio-decoder': t => [t('healthDecoder'), t('healthDecoderHelp')],
  model: t => [t('healthModel'), t('healthModelHelp')],
  worker: t => [t('healthWorker'), t('healthWorkerHelp')],
  supervisor: t => [t('healthSupervisor'), t('healthSupervisorHelp')],
  consent: t => [t('healthConsent'), t('healthConsentHelp')],
};
const otherService = t => [t('healthService'), t('healthServiceHelp')];
const TONE = { ok: 'ok', warning: 'warning' };
const statusWords = (t, status) => (status === 'ok' ? t('healthOK') : status === 'warning' ? t('healthWarning') : t('healthError'));

export function renderHealth(host, app) {
  const t = app.i18n.forModule('setup');
  const { h } = app;
  let answer = null;   // the core's last `{ checks }`
  let stage = 'asking';   // then 'shown' or 'failed'
  let asked = 0;
  let gone = false;

  function rowOf(check) {
    const [name, help] = (WORDS[check.id] ?? otherService)(t);
    const ready = check.status === 'ok';
    return h('li', { class: 'health-row', dataset: { check: String(check.id), status: String(check.status) } },
      h('span', { class: `health-status health-status-${TONE[check.status] ?? 'error'}` }, statusWords(t, check.status)),
      h('div', { class: 'health-text' },
        h('strong', { class: 'health-name' }, name),
        h('p', { class: 'health-help' }, help),
        ready ? null : h('p', { class: 'health-detail' }, String(check.detail ?? '')),
        check.id === 'model' && !ready
          ? h('button', { type: 'button', class: 'button', dataset: { action: 'download-model' }, on: { click: () => app.router.navigate({ name: 'settings', section: 'transcription' }) } }, t('downloadModel'))
          : null,
        h('details', { class: 'health-details' },
          h('summary', { 'aria-label': `${t('healthDetails')}: ${name}` }, t('healthDetails')),
          h('p', { class: 'health-id' }, String(check.id)),
          ready ? h('p', {}, String(check.detail ?? '')) : null)));
  }

  function draw() {
    const checks = Array.isArray(answer?.checks) ? answer.checks : [];
    const back = h('button', { type: 'button', class: 'icon-button health-back', 'aria-label': t('back'), title: t('back'), dataset: { action: 'back' }, on: { click: () => app.router.navigate({ name: 'home' }) } });
    back.append(svgIcon(app.doc, 'back'));
    host.replaceChildren(h('div', { class: 'health' },
      h('header', { class: 'health-head' }, back, h('h1', {}, t('healthTitle'))),
      h('h2', { class: 'health-overview' }, t('healthOverview')),
      h('p', { class: 'health-intro' }, t('healthIntro')),
      h('button', { type: 'button', class: 'button', dataset: { action: 'check-again' }, disabled: stage === 'asking', on: { click: ask } }, t('checkAgain')),
      h('p', { class: 'health-state', role: 'status' }, stage === 'asking' ? t('healthChecking') : ''),
      stage === 'failed' ? h('p', { class: 'health-problem', role: 'alert', dataset: { healthProblem: '' } }, t('healthFailed')) : null,
      stage === 'shown' && !checks.length ? h('p', { class: 'health-problem' }, t('noChecks')) : null,
      checks.length ? h('ul', { class: 'health-rows' }, checks.map(rowOf)) : null));
  }

  // Only the newest ask's answer is shown, so an older one landing late cannot undo it.
  async function ask() {
    const mine = ++asked;
    stage = 'asking';
    draw();
    let next = null;
    try {
      next = await app.call('health');
    } catch {
      next = null;
    }
    if (gone || mine !== asked) return;
    if (next) { answer = next; stage = 'shown'; } else { answer = null; stage = 'failed'; }
    draw();
  }

  const offLanguage = app.i18n.onChange(draw);
  ask();
  return { unmount() { gone = true; offLanguage(); } };
}
