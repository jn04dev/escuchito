// The first-run setup page (UI-12, MOD-6): the steps of 0.2.10's setup, carried, with the
// consent text of C9, a pairing step (L21's control) and a model step (L20's control). The
// shell shows setup for every route while setup is needed, so the page follows two of them:
// #/health shows Health Check in place of the steps (0.2.10 let it open during setup, and W19's
// forcing step opens it before consent), and the model's settings, where the no-model banner's
// action goes, bring setup to its model step.
//
//   renderSetup(host, app, { modelStep, pairingStep })   draws the page into `host`; the two
//       functions mount the embedded controls (pendant.mountPairingStep, settings.mountModelStep)
//       and return `{ unmount() }`. Returns `{ unmount() }`.
import { renderHealth } from './health.js';

export const STEPS = Object.freeze(['consent', 'announcement', 'source', 'pairing', 'folder', 'model', 'first-note']);

// Where each window's setup is, and what was chosen and not yet saved, so a remount of the page
// (the shell remounts it when the route's Settings section changes: L16's deferred row 1)
// carries on where it was. Keyed by the window's `app`; dropped when setup finishes.
// `sawConsent`: this window's setup drew the consent step, so its text has been read.
// `queue`: the settings saves still to answer, shared by every page of this setup.
const progress = new WeakMap();

export function renderSetup(host, app, embeds) {
  const t = app.i18n.forModule('setup');
  const { h } = app;
  const settings = app.state.settings() ?? {};
  if (!progress.has(app)) {
    const announced = settings.consent_accepted === true && Number.isInteger(settings.onboarding_step) && settings.onboarding_step >= 3;
    progress.set(app, { at: resumeAt(settings), draft: { consent: settings.consent_accepted === true, announcement: announced, source: settings.source === 'omi' ? 'omi' : 'mic', folder: String(settings.transcripts_dir ?? '') }, sawConsent: false, queue: Promise.resolve() });
  }
  const place = progress.get(app);
  const { draft } = place;
  let at = place.at;
  let problem = null;
  let health = null;   // Health Check, shown in place of the steps while the route is #/health
  // Once unmounted (the shell remounted the page, or setup ended), an answer that arrives later
  // draws nothing: the host is the new page's.
  let gone = false;
  // The embedded control of the step shown (L21's pairing, L20's model): mounted once when its
  // step is reached, kept across redraws of that step, unmounted when the step is left.
  let embed = null;
  // Saves go to the core one at a time, in the order they were made (0.2.10's settings queue,
  // settings-save.test.mjs): a refused one leaves the rest to run. The queue is the window's,
  // so a page remounted while an older page's save waits sends its own after it.
  const save = values => {
    const run = place.queue.then(() => app.call('settings.set', { values }));
    place.queue = run.catch(() => {});
    return run;
  };

  // Each step's words and controls. Every key is a quoted literal, so the lint checks it.
  const views = {
    consent: () => ({
      title: t('consentTitle'),
      body: [
        h('p', { dataset: { consentText: '' } }, t('consentBody')),
        h('label', { class: 'setup-check' },
          h('input', { type: 'checkbox', name: 'consent', checked: draft.consent, on: { change: event => { draft.consent = event.target.checked; } } }),
          ' ', t('consentCheck')),
      ],
      problem: () => (draft.consent ? null : t('consentNeeded')),
      values: () => ({ consent_accepted: true }),
    }),
    announcement: () => ({
      title: t('announcementTitle'),
      body: [
        h('p', {}, t('announcementBody')),
        h('label', { class: 'setup-check' },
          h('input', { type: 'checkbox', name: 'announcement', checked: draft.announcement, on: { change: event => { draft.announcement = event.target.checked; } } }),
          ' ', t('announcementCheck')),
      ],
      problem: () => (draft.announcement ? null : t('announcementNeeded')),
    }),
    source: () => ({
      title: t('sourceTitle'),
      body: [
        h('p', {}, t('sourceBody')),
        h('div', { class: 'setup-choices', role: 'group', 'aria-label': t('sourceTitle') },
          choice('mic', t('sourceMic'), t('sourceMicHelp')),
          choice('omi', t('sourceOmi'), t('sourceOmiHelp'))),
      ],
      values: () => ({ source: draft.source }),
    }),
    pairing: () => ({ title: t('pairingTitle'), body: [h('p', {}, t('pairingBody')), embedded('pairing-step', embeds.pairingStep)] }),
    folder: () => ({
      title: t('folderTitle'),
      body: [
        h('p', {}, t('folderBody')),
        h('div', { class: 'setup-folder' },
          field('folder', draft.folder, t('folderLabel'), value => { draft.folder = value; }),
          h('button', { type: 'button', class: 'button', dataset: { action: 'choose-folder' }, on: { click: chooseFolder } }, t('chooseFolder'))),
        h('p', { class: 'setup-hint' }, t('folderHint')),
      ],
      // Sent only when changed: the core restarts its children when the folder changes.
      values: () => (draft.folder === String(app.state.settings()?.transcripts_dir ?? '') ? {} : { transcripts_dir: draft.folder }),
    }),
    model: () => ({ title: t('modelTitle'), body: [h('p', {}, t('modelBody')), embedded('model-step', embeds.modelStep)] }),
    'first-note': () => ({
      title: t('firstNoteTitle'),
      body: [h('p', {}, t('firstNoteBody'))],
      last: [
        h('button', { type: 'button', class: 'button', dataset: { action: 'finish' }, on: { click: () => finish(false) } }, t('finish')),
        h('button', { type: 'button', class: 'button button-primary', dataset: { action: 'first-note' }, on: { click: () => finish(true) } }, t('startFirstNote')),
      ],
    }),
  };

  function embedded(name, mount) {
    if (embed?.name !== name) {
      dropEmbed();
      embed = { name, mount, host: h('div', { class: 'setup-embed', dataset: { embed: name } }), region: null };
    }
    return embed.host;
  }
  function dropEmbed() {
    embed?.region?.unmount?.();
    embed = null;
  }

  // A text field whose value is set as a property (an attribute is only a default).
  function field(name, value, label, onInput) {
    const input = h('input', { type: 'text', name, autocomplete: 'off', spellcheck: 'false', 'aria-label': label, on: { input: event => onInput(event.target.value) } });
    input.value = value;
    return input;
  }

  async function chooseFolder() {
    let picked = null;
    try { picked = await app.rpc.native('choose_folder'); } catch { /* no picker: the field still takes a typed path */ }
    if (gone || typeof picked !== 'string' || !picked) return;
    draft.folder = picked;
    const input = host.querySelector('input[name="folder"]');
    if (input) input.value = picked;
  }

  // The interface language (the core's setting, FACTS 14): chosen here so consent is read in it.
  // The page redraws in it when the core's status says so.
  function language(code, label) {
    const pick = () => { if (app.i18n.language() !== code) save({ language: code }).catch(() => {}); };
    return h('button', { type: 'button', class: 'setup-language-choice', lang: code, 'aria-pressed': String(app.i18n.language() === code), dataset: { language: code }, on: { click: pick } }, label);
  }

  function choice(source, label, help) {
    const pick = () => { draft.source = source; draw(); };
    return h('button', { type: 'button', class: 'setup-choice', 'aria-pressed': String(draft.source === source), dataset: { action: 'source', source }, on: { click: pick } },
      h('strong', {}, label), h('span', { class: 'setup-choice-help' }, help));
  }

  // What holds focus, as a selector that finds its twin after a redraw.
  function focusKey(element) {
    if (!element || !host.contains(element)) return null;
    const data = element.dataset;
    if (data.language) return `[data-language="${data.language}"]`;
    if (data.source) return `[data-source="${data.source}"]`;
    if (data.action) return `[data-action="${data.action}"]`;
    if (data.stepTitle !== undefined) return '[data-step-title]';
    return element.getAttribute('name') ? `[name="${element.getAttribute('name')}"]` : null;
  }

  // `toStep`: a new step is shown, and focus goes to its title; otherwise focus stays on the
  // control that held it.
  function draw({ toStep = false } = {}) {
    if (gone || health) return;
    const focused = focusKey(host.ownerDocument.activeElement);
    const name = STEPS[at];
    if (name === 'consent') place.sawConsent = true;
    const view = views[name]();
    if (embed && !view.body.includes(embed.host)) dropEmbed();
    host.replaceChildren(h('div', { class: 'setup' },
      h('header', { class: 'setup-head' },
        h('div', { class: 'setup-top' },
          h('p', { class: 'setup-eyebrow' }, t('appName')),
          h('div', { class: 'setup-language', role: 'group', 'aria-label': t('languageLabel') },
            language('en', t('languageEn')), language('es', t('languageEs')))),
        h('h1', {}, t('title')),
        h('p', { class: 'setup-intro' }, t('intro'))),
      h('ol', { class: 'setup-progress', 'aria-hidden': 'true' }, STEPS.map((_, step) => h('li', { class: step <= at ? 'is-done' : null }))),
      h('section', { class: 'setup-card', dataset: { step: name } },
        h('p', { class: 'setup-count', dataset: { stepCount: '' } }, t('stepOf', { n: at + 1, total: STEPS.length })),
        h('h2', { class: 'setup-step-title', tabindex: '-1', dataset: { stepTitle: '' } }, view.title),
        h('div', { class: 'setup-body' }, view.body),
        problem ? h('p', { class: 'setup-problem', role: 'alert', dataset: { stepProblem: '' } }, problem) : null,
        h('footer', { class: 'setup-nav' },
          at > 0 ? h('button', { type: 'button', class: 'button', dataset: { action: 'back' }, on: { click: back } }, t('back')) : h('span'),
          view.last ? h('div', { class: 'setup-finish' }, view.last)
            : h('button', { type: 'button', class: 'button button-primary', dataset: { action: 'next' }, on: { click: next } }, t('next'))))));
    if (embed && !embed.region) embed.region = embed.mount(embed.host, app);
    const focus = toStep ? '[data-step-title]' : focused;
    if (focus) host.querySelector(focus)?.focus();
  }

  // Next saves the step's values with the step reached (`onboarding_step`, counted from 1), so
  // setup resumes there; it moves on only once the core has taken them.
  async function next() {
    const view = views[STEPS[at]]();
    problem = view.problem?.() ?? null;
    if (problem) { draw(); return; }
    setBusy(true);
    try {
      await save({ ...view.values?.(), onboarding_step: at + 2 });
    } catch {
      // The core's words show as an error toast (app.call, W33); what was typed stays, and
      // Next again retries.
      setBusy(false);
      return;
    }
    if (gone) return;
    at += 1;
    place.at = at;
    draw({ toStep: true });
  }

  // The last step completes setup, with a first note or without. The one-time notice of 1.0.0
  // says what the consent text says, so it is marked seen in the same save when this setup drew
  // the consent step. A setup resumed past consent (0.2.10's unfinished one) leaves it due, and
  // the notice shows over the home. The home is the route first, so the page under setup is
  // never a section of Settings left in the hash.
  async function finish(withNote) {
    setBusy(true);
    if (app.router.current().name !== 'home') app.router.navigate({ name: 'home' });
    const seen = place.sawConsent ? { notice_1_0_0_shown: true } : {};
    try {
      await save({ onboarding_complete: true, ...seen, onboarding_step: STEPS.length });
    } catch {
      setBusy(false);
      return;
    }
    progress.delete(app);
    if (withNote) await app.call('command', { kind: 'start_capture', payload: { source: draft.source } }).catch(() => {});
  }

  function setBusy(busy) {
    if (gone) return;
    for (const button of host.querySelectorAll('.setup-nav button')) button.disabled = busy;
  }

  function back() {
    problem = null;
    at = Math.max(0, at - 1);
    place.at = at;
    draw({ toStep: true });
  }

  // The route while setup shows: #/health shows Health Check in place of the steps; the model's
  // settings (#/settings/transcription, where the no-model banner's "Download the model…" goes)
  // bring setup to its model step, once consent is given. A page already unmounted follows
  // nothing: the router still calls a listener removed during the same route change.
  function follow(route) {
    if (gone) return;
    if (route?.name === 'health') {
      if (!health) { dropEmbed(); health = renderHealth(host, app); }
      return;
    }
    if (health) { health.unmount(); health = null; draw({ toStep: true }); }
    const model = STEPS.indexOf('model');
    if (route?.name === 'settings' && route.section === 'transcription' && app.state.settings()?.consent_accepted === true && at !== model) {
      at = model;
      place.at = at;
      problem = null;
      draw({ toStep: true });
    }
  }

  const offLanguage = app.i18n.onChange(() => draw());
  const offRoute = app.router.on(follow);
  draw();
  follow(app.router.current());
  return {
    unmount() {
      gone = true;
      offLanguage();
      offRoute();
      health?.unmount();
      dropEmbed();
    },
  };
}

// The step to open at: the one the core recorded (counted from 1; 0.2.10's eight steps end in
// its last, which is this setup's last too), but the first while consent is not given.
function resumeAt(settings) {
  if (settings.consent_accepted !== true) return 0;
  const recorded = Number.isInteger(settings.onboarding_step) ? settings.onboarding_step : 1;
  return Math.min(Math.max(recorded, 1), STEPS.length) - 1;
}
