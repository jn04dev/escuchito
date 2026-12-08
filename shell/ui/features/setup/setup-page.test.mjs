// The first-run setup page (UI-12, MOD-6), through the shell over the fake core: a new scratch
// profile (the fake's `onboarding` state: onboarding not complete, consent not given).
import test from 'node:test';
import assert from 'node:assert/strict';
import { startSetup } from './setup-harness.mjs';

const firstRun = (settings = {}) => ({ state: ['onboarding'], settings });

test('a first run opens setup at its first step, consent, in place of the home', async () => {
  const { root, page, step } = await startSetup({ core: firstRun() });
  assert.equal(root.dataset.route, 'setup');
  assert.equal(step(), 'consent');
  assert.match(page().querySelector('[data-step-count]').textContent, /^Step 1 of 7$/);
  assert.ok(page().querySelector('input[type="checkbox"][name="consent"]'));
  assert.ok(page().querySelector('[data-action="next"]'));
  assert.equal(!!page().querySelector('[data-action="back"]'), false, 'no Back on the first step');
});

// C9: the words about sending to the vault and JEV checks are gone; the text says audio is
// kept for 30 days by default and that voices are labelled.
test('the consent text no longer speaks of the vault or JEV, and says audio is kept 30 days and voices are labelled (C9)', async () => {
  for (const [language, gone, kept, voices] of [['en', /vault|JEV/i, /30 days/, /voices?\b[^.]*label/i], ['es', /bóveda|JEV/i, /30 días/, /voces[^.]*(etiquet|identific)/i]]) {
    const { page } = await startSetup({ core: firstRun({ language }) });
    const body = page().querySelector('[data-consent-text]').textContent;
    assert.doesNotMatch(body, gone, language);
    assert.match(body, kept, language);
    assert.match(body, voices, language);
    assert.match(body, language === 'en' ? /transcribed on this Mac/ : /se transcriben en esta Mac/, language);
  }
});

test('Next without consent stays on the step, says why, and sends the core nothing', async () => {
  const { core, page, step, press } = await startSetup({ core: firstRun() });
  await press('next');
  assert.equal(step(), 'consent');
  const why = page().querySelector('[data-step-problem]');
  assert.equal(why.getAttribute('role'), 'alert');
  assert.match(why.textContent, /tick the box/i);
  assert.deepEqual([core.settings().consent_accepted, core.settings().onboarding_step], [false, 0]);
});

test('with consent ticked, Next saves it and the step reached, then shows the announcement', async () => {
  const { core, page, step, press, tick } = await startSetup({ core: firstRun() });
  await tick('consent');
  await press('next');
  assert.deepEqual([core.settings().consent_accepted, core.settings().onboarding_step, core.settings().onboarding_complete], [true, 2, false]);
  assert.equal(step(), 'announcement');
  assert.match(page().querySelector('[data-step-count]').textContent, /^Step 2 of 7$/);
  const marks = [...page().querySelectorAll('.setup-progress li')];
  assert.deepEqual([marks.length, marks.filter(mark => mark.classList.contains('is-done')).length], [7, 2]);
  assert.equal(page().querySelector('.setup-progress').getAttribute('aria-hidden'), 'true', 'the count says it in words');
  assert.ok(page().querySelector('[data-action="back"]'));
  assert.equal(!!page().querySelector('[data-step-problem]'), false);
});

test('Next without announcement stays on the step, says why, and sends the core nothing', async () => {
  for (const [language, expected] of [['en', /tick the box/i], ['es', /marca la casilla/i]]) {
    const { core, page, step, press } = await startSetup({ core: firstRun({ consent_accepted: true, onboarding_step: 2, language }) });
    assert.equal(step(), 'announcement');
    await press('next');
    assert.equal(step(), 'announcement', language);
    const why = page().querySelector('[data-step-problem]');
    assert.ok(why, language);
    assert.equal(why.getAttribute('role'), 'alert', language);
    assert.match(why.textContent, expected, language);
    assert.equal(core.settings().onboarding_step, 2, language);
  }
});

test('with announcement ticked, Next saves the step reached and shows source; Back keeps it ticked', async () => {
  const { core, page, step, press, tick } = await startSetup({ core: firstRun({ consent_accepted: true, onboarding_step: 2 }) });
  await press('next');
  assert.equal(step(), 'announcement');
  await tick('announcement');
  await press('next');
  assert.deepEqual([core.settings().onboarding_step, step()], [3, 'source']);
  assert.equal(!!page().querySelector('[data-step-problem]'), false);
  await press('back');
  assert.equal(step(), 'announcement');
  assert.equal(page().querySelector('input[name="announcement"]').hasAttribute('checked'), true);
});

test('resuming past the announcement step keeps announcement ticked when going Back', async () => {
  const { page, step, press } = await startSetup({ core: firstRun({ consent_accepted: true, onboarding_step: 3 }) });
  assert.equal(step(), 'source');
  await press('back');
  assert.equal(step(), 'announcement');
  assert.equal(page().querySelector('input[name="announcement"]').hasAttribute('checked'), true);
  await press('next');
  assert.equal(step(), 'source');
});

test('setup resumes at the step the core recorded, but never past consent while consent is not given', async () => {
  const opened = async settings => (await startSetup({ core: firstRun(settings) })).step();
  assert.equal(await opened({ consent_accepted: true, onboarding_step: 4 }), 'pairing');
  assert.equal(await opened({ consent_accepted: true, onboarding_step: 99 }), 'first-note');
  assert.equal(await opened({ consent_accepted: false, onboarding_step: 4 }), 'consent');
  // 0.2.10 counted eight steps; its last two were "You are ready".
  assert.equal(await opened({ consent_accepted: true, onboarding_step: 8 }), 'first-note');
});

test('Back returns to the step before, with what was chosen there still chosen', async () => {
  const { page, step, press, tick } = await startSetup({ core: firstRun() });
  await tick('consent');
  await press('next');
  await press('back');
  assert.equal(step(), 'consent');
  assert.equal(page().querySelector('input[name="consent"]').hasAttribute('checked'), true);
});

test('the source step offers the microphone and the pendant, shows the one chosen, and Next saves it', async () => {
  const { core, page, step, press } = await startSetup({ core: firstRun({ consent_accepted: true, onboarding_step: 3, source: 'mic' }) });
  const choice = source => page().querySelector(`[data-action="source"][data-source="${source}"]`);
  assert.deepEqual(['mic', 'omi'].map(source => choice(source).getAttribute('aria-pressed')), ['true', 'false']);
  choice('omi').click();
  await new Promise(done => setImmediate(done));
  assert.deepEqual(['mic', 'omi'].map(source => choice(source).getAttribute('aria-pressed')), ['false', 'true']);
  assert.equal(core.settings().source, 'mic', 'a choice alone saves nothing');
  await press('next');
  assert.deepEqual([core.settings().source, core.settings().onboarding_step, step()], ['omi', 4, 'pairing']);
});

test('the pairing step embeds the pendant\'s pairing control (L21) and leaving the step unmounts it; it can be skipped', async () => {
  const { core, page, step, press, embedded } = await startSetup({ core: firstRun({ consent_accepted: true, onboarding_step: 4 }) });
  assert.deepEqual(embedded, [['mount', 'pairing', 'pairing-step']]);
  assert.equal(page().querySelector('[data-embed="pairing-step"]').textContent, '[pairing]');
  await press('next');
  assert.deepEqual(embedded, [['mount', 'pairing', 'pairing-step'], ['unmount', 'pairing']]);
  assert.deepEqual([step(), core.settings().onboarding_step], ['folder', 5], 'Next goes on without a pendant');
});

test('the model step embeds the model\'s install and download (L20, MOD-6); Next goes on without it and the page\'s end unmounts it', async () => {
  const { app, core, page, step, press, embedded, settle } = await startSetup({ core: firstRun({ consent_accepted: true, onboarding_step: 6 }) });
  assert.equal(step(), 'model');
  assert.deepEqual(embedded, [['mount', 'model', 'model-step']]);
  assert.equal(page().querySelector('[data-embed="model-step"]').textContent, '[model]');
  await press('back');
  await press('next');
  assert.deepEqual(embedded.map(([what, name]) => `${what} ${name}`), ['mount model', 'unmount model', 'mount model']);
  await core.call('settings.set', { values: { onboarding_complete: true } });
  await settle();
  assert.equal(embedded.at(-1).join(' '), 'unmount model', 'setup done: the page and its embedded control go');
  assert.equal(app.router.current().name, 'home');
});

const atFolder = { consent_accepted: true, onboarding_step: 5, transcripts_dir: '/fake-core/export' };

test('the export folder step shows the folder set, takes one from the picker, and Next saves it (MIG-3)', async () => {
  const { app, core, page, step, press } = await startSetup({ core: firstRun(atFolder) });
  assert.equal(step(), 'folder');
  assert.equal(page().querySelector('[data-step-title]').textContent, 'Export folder');
  assert.equal(page().querySelector('input[name="folder"]').value, '/fake-core/export');
  const asked = [];
  app.rpc.native = async command => { asked.push(command); return '/fake-core/picked'; };
  await press('choose-folder');
  assert.deepEqual(asked, ['choose_folder']);
  assert.equal(page().querySelector('input[name="folder"]').value, '/fake-core/picked');
  assert.equal(core.settings().transcripts_dir, '/fake-core/export', 'picking alone saves nothing');
  await press('next');
  assert.deepEqual([core.settings().transcripts_dir, core.settings().onboarding_step, step()], ['/fake-core/picked', 6, 'model']);
});

test('a picker closed without a choice leaves the folder as it was', async () => {
  const { page, press } = await startSetup({ core: firstRun(atFolder) });
  await press('choose-folder');
  assert.equal(page().querySelector('input[name="folder"]').value, '/fake-core/export');
});

test('a folder the core refuses keeps setup on the step with the typed folder, and its words show; Next again retries', async () => {
  let refuse = true;
  const wrap = core => ({ ...core, call: async (method, params) => {
    if (method === 'settings.set' && refuse && 'transcripts_dir' in (params?.values ?? {})) throw new Error('ValueError: the export folder must not be inside the app\'s data folder');
    return core.call(method, params);
  } });
  const { doc, core, page, step, press, type } = await startSetup({ core: firstRun(atFolder), wrap });
  await type('folder', '/fake-core/home/inside');
  await press('next');
  assert.equal(step(), 'folder');
  assert.equal(page().querySelector('input[name="folder"]').value, '/fake-core/home/inside');
  assert.match(doc.querySelector('.toast-error').textContent, /must not be inside/);
  assert.deepEqual([core.settings().transcripts_dir, core.settings().onboarding_step], ['/fake-core/export', 5]);
  refuse = false;
  await press('next');
  assert.deepEqual([core.settings().transcripts_dir, step()], ['/fake-core/home/inside', 'model']);
});

const atLast = { consent_accepted: true, onboarding_step: 7, source: 'mic' };

test('Finish setup completes it, marks the 1.0.0 notice as seen (the consent text said the same), and opens the home', async () => {
  const commands = [];
  const { core, root, page, press, env } = await startSetup({ core: firstRun(atLast), hash: '#/deleted' });
  core.on('command_result', row => commands.push(row));
  assert.equal(!!page().querySelector('[data-action="next"]'), false, 'the last step has no Next');
  await press('finish');
  assert.deepEqual([core.settings().onboarding_complete, core.settings().notice_1_0_0_shown, core.settings().onboarding_step], [true, true, 7]);
  assert.equal(root.dataset.route, 'home');
  assert.equal(env.location.hash, '#/');
  assert.deepEqual(commands, [], 'no recording starts');
});

test('Start first note completes setup, then starts a recording from the source chosen', async () => {
  const { core, root, press } = await startSetup({ core: firstRun({ ...atLast, source: 'omi' }) });
  await press('first-note');
  assert.equal(core.settings().onboarding_complete, true);
  assert.equal(root.dataset.route, 'home');
  const { state, session } = await core.call('status');
  assert.deepEqual([state, session?.source], ['recording', 'omi']);
});

test('the language can be chosen on the setup page: it is saved to the core, the page speaks it, and what was ticked stays', async () => {
  const { core, page, step, press, tick } = await startSetup({ core: firstRun() });
  const pressed = () => ['en', 'es'].map(language => page().querySelector(`[data-language="${language}"]`).getAttribute('aria-pressed'));
  assert.deepEqual(pressed(), ['true', 'false']);
  await tick('consent');
  page().querySelector('[data-language="es"]').click();
  await new Promise(done => setImmediate(done));
  await press('next').catch(() => {}); // a second action while the first is saved waits its turn
  assert.equal(core.settings().language, 'es');
  assert.equal(page().querySelector('h1').textContent, 'Configura Escuchito');
  assert.deepEqual(pressed(), ['false', 'true']);
  assert.equal(step(), 'announcement', 'the tick survived the change of language, and Next went on');
  assert.match(page().querySelector('[data-step-count]').textContent, /^Paso 2 de 7$/);
});

test('focus moves to the new step\'s title after Next and Back, and stays on the control pressed when the step redraws', async () => {
  const { doc, page, press, tick } = await startSetup({ core: firstRun() });
  await tick('consent');
  await press('next');
  assert.equal(doc.activeElement.dataset.stepTitle, '', 'the announcement\'s title');
  assert.equal(doc.activeElement.textContent, 'The announcement');
  await tick('announcement');
  await press('next');
  const omi = page().querySelector('[data-source="omi"]');
  omi.focus();
  omi.click();
  await new Promise(done => setImmediate(done));
  assert.equal(doc.activeElement.dataset.source, 'omi');
  assert.equal(doc.activeElement.getAttribute('aria-pressed'), 'true');
  const spanish = page().querySelector('[data-language="es"]');
  spanish.focus();
  spanish.click();
  await new Promise(done => setImmediate(done));
  await press('back').catch(() => {});
  assert.equal(doc.activeElement.textContent, 'El anuncio');
});

// Deferred row 1 of L16: the no-model banner's "Download the model…" navigates to Settings'
// Transcription section, which remounts the setup page (its key carries the section).
test('the no-model banner\'s action during setup remounts the page, and what was typed is kept', async () => {
  const { doc, page, step, settle, banners, type, press } = await startSetup({ core: { state: ['onboarding', 'no-model'], settings: atFolder } });
  assert.deepEqual(banners(), ['no-model']);
  await type('folder', '/fake-core/typed');
  doc.querySelector('[data-state="no-model"] button').click();
  await settle();
  assert.equal(step(), 'model');
  await press('back');
  assert.equal(step(), 'folder');
  assert.equal(page().querySelector('input[name="folder"]').value, '/fake-core/typed');
});

// W19's forcing step (plan Appendix A): a new scratch profile before consent; open Health Check
// from the three-dots menu. The shell shows setup for every route while setup is needed, so the
// setup page shows Health Check itself while the route is #/health.
test('Health Check opens from the three-dots menu during setup (W19), and Back returns to the step', async () => {
  const { doc, page, step, settle, embedded } = await startSetup({ core: firstRun({ consent_accepted: true, onboarding_step: 4 }) });
  assert.equal(step(), 'pairing');
  doc.querySelector('[data-action="more"]').click();
  [...doc.querySelectorAll('.menu-item')].find(item => item.textContent === 'Health Check').click();
  await settle();
  assert.equal(page().querySelector('h1').textContent, 'Health Check');
  assert.equal(step(), null);
  assert.deepEqual(embedded.at(-1), ['unmount', 'pairing']);
  page().querySelector('[data-action="back"]').click();
  await settle();
  assert.equal(step(), 'pairing');
  assert.equal(doc.activeElement.dataset.stepTitle, '');
});

test('W19: before consent, Health Check during setup reads Recording consent: Needs attention', async () => {
  const { page } = await startSetup({ core: firstRun(), hash: '#/health' });
  const consent = page().querySelector('[data-check="consent"]');
  assert.equal(consent.querySelector('.health-status').textContent, 'Needs attention');
});

// A new user has no model, so the no-model banner shows over all of setup; its action opens the
// model's settings, which the shell shows as the setup page. Setup takes it to its model step.
test('the banner\'s "Download the model…" during setup goes to the model step once consent is given', async () => {
  const { doc, step, settle, embedded } = await startSetup({ core: { state: ['onboarding', 'no-model'], settings: { consent_accepted: true, onboarding_step: 3 } } });
  assert.equal(step(), 'source');
  doc.querySelector('[data-state="no-model"] button').click();
  await settle();
  assert.equal(step(), 'model');
  assert.deepEqual(embedded.at(-1), ['mount', 'model', 'model-step']);
  assert.equal(doc.activeElement.textContent, 'The speech model');
});

test('before consent, the banner\'s action leaves setup at consent', async () => {
  const { doc, step, settle } = await startSetup({ core: { state: ['onboarding', 'no-model'] } });
  doc.querySelector('[data-state="no-model"] button').click();
  await settle();
  assert.equal(step(), 'consent');
});

// The banner's action remounts the page (its key carries the Settings section); the page it
// replaced must not follow the routes after it, or a Health Check nobody unmounts is drawn into
// the page slot and redraws over setup and Settings at each change of language.
test('after the banner\'s remount, Health Check is drawn once, and nothing of it is left over setup or Settings', async () => {
  const asked = [];
  const wrap = core => ({ ...core, call: (method, params) => { asked.push(method); return core.call(method, params); } });
  const { app, doc, page, step, settle, press } = await startSetup({ core: { state: ['onboarding', 'no-model'], settings: { consent_accepted: true, onboarding_step: 3 } }, wrap });
  doc.querySelector('[data-state="no-model"] button').click();   // to #/settings/transcription
  await settle();
  assert.equal(step(), 'model');
  const healthAsks = () => asked.filter(method => method === 'health').length;
  const before = healthAsks();   // the shell asks too, for its banners
  app.router.navigate({ name: 'health' });
  await settle();
  assert.equal(healthAsks() - before, 1, 'one Health Check asked the core');
  page().querySelector('[data-action="back"]').click();   // to #/
  await settle();
  page().querySelector('[data-language="es"]').click();
  await settle();
  assert.equal(page().querySelector('h1').textContent, 'Configura Escuchito');
  assert.deepEqual([step(), !!page().querySelector('.health')], ['model', false]);
  await press('next');
  await press('finish');
  app.router.navigate({ name: 'settings' });
  await settle();
  await app.call('settings.set', { values: { language: 'en' } });
  await settle();
  assert.equal(!!page().querySelector('.health'), false, 'no Health Check over Settings');
});
