// W16 (plan Appendix A): nothing is recorded or imported before consent. setup.checkConsent(app)
// is the one owner of that rule (plan 6.3): the record control asks it before every
// start_capture (Record and Resume), and import before the picker and before ingest_paths
// (the picker and a drop). Import keeps its own words; Record says setup's.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { startPendant } from '../../testing/pendant-window.js';
import pendantEn from '../../i18n/pendant.en.js';
import pendantEs from '../../i18n/pendant.es.js';
import setupEn from '../../i18n/setup.en.js';
import setupEs from '../../i18n/setup.es.js';

const paused = { state: 'paused', session: { id: 900, status: 'open', source: 'mic', duration_s: 12, capture_started_at: '2026-11-20T15:39:00-07:00' } };
const drop = (w, paths) => w.env.__TAURI__.event.emit('tauri://drag-drop', { paths });
const sent = w => w.core.pendant.calls.filter(([method]) => method === 'command').map(([, params]) => params);
const errors = w => [...w.doc.querySelectorAll('.toast-error .toast-text')].map(node => node.textContent);

// Each way in: how to open the window, what to press, and what it sends once consent is given.
const ACTIONS = {
  record: {
    state: {},
    act: w => w.press('record'),
    words: { en: setupEn.recordingNeedsConsent, es: setupEs.recordingNeedsConsent },
    sends: [{ kind: 'start_capture', payload: { source: 'mic' } }],
  },
  resume: {
    state: paused,
    act: w => w.press('pause-resume'),
    words: { en: setupEn.recordingNeedsConsent, es: setupEs.recordingNeedsConsent },
    sends: [{ kind: 'start_capture', payload: { source: 'mic' } }],
  },
  'import (picker)': {
    state: {},
    act: w => w.press('import'),
    words: { en: pendantEn.importNeedsConsent, es: pendantEs.importNeedsConsent },
    sends: [{ kind: 'ingest_paths', payload: { paths: ['/fake/notes.wav'] } }],
  },
  'import (drop)': {
    state: {},
    act: async w => { await drop(w, ['/fake/notes.wav']); await w.settle(); },
    words: { en: pendantEn.importNeedsConsent, es: pendantEs.importNeedsConsent },
    sends: [{ kind: 'ingest_paths', payload: { paths: ['/fake/notes.wav'] } }],
  },
};

function open(action, settings) {
  const asked = [];
  const native = { choose_files: () => { asked.push('choose_files'); return ['/fake/notes.wav']; } };
  return startPendant({ core: { settings: { source: 'mic', ...settings } }, state: ACTIONS[action].state, native }).then(w => ({ w, asked }));
}

for (const action of Object.keys(ACTIONS)) {
  test(`${action} before consent sends nothing and says why, in English and Spanish (W16)`, async () => {
    for (const language of ['en', 'es']) {
      const { w, asked } = await open(action, { consent_accepted: false, language });
      await ACTIONS[action].act(w);
      assert.deepEqual(sent(w), [], `${action} (${language}) sends nothing`);
      assert.deepEqual(asked, [], `${action} (${language}) opens no picker`);
      assert.deepEqual(errors(w), [ACTIONS[action].words[language]], `${action} (${language}) says why, once`);
    }
  });

  test(`${action} after consent sends as before`, async () => {
    const { w } = await open(action, { consent_accepted: true });
    await ACTIONS[action].act(w);
    assert.deepEqual(sent(w), ACTIONS[action].sends);
    assert.deepEqual(errors(w), []);
  });
}

// The rule has one owner: a feature that read `consent_accepted` itself would drift from it.
test('the record control and import ask setup.checkConsent, and never read consent_accepted themselves', () => {
  const problems = [];
  for (const file of ['capture.js', 'importing.js']) {
    const code = fs.readFileSync(new URL(`./${file}`, import.meta.url), 'utf8').replace(/\/\*[\s\S]*?\*\/|\/\/.*$/gm, '');
    if (!/import \{[^}]*\bcheckConsent\b[^}]*\} from '\.\.\/setup\/setup\.js';/.test(code)) problems.push(`${file} does not import checkConsent`);
    if (!/\bcheckConsent\(app\b/.test(code)) problems.push(`${file} does not call checkConsent(app)`);
    if (/consent_accepted/.test(code)) problems.push(`${file} reads consent_accepted itself`);
  }
  assert.deepEqual(problems, []);
});
