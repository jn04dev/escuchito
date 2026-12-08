import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { DICTIONARIES, FEATURES } from './main.js';

const UI = new URL('./', import.meta.url);

// Plan 6.3: each feature folder and the functions it exports for the shell and the other
// features to call. A lane fills the bodies; the names and arguments are the contract.
const CONTRACT = {
  library: { mountRecent: 2, mountCalendar: 2, mountSearch: 2, mountDeleted: 2, currentSelection: 0 },
  reader: { mountReader: 2, openRecording: 2, currentRecording: 0 },
  export: { openExportSheet: 2 },
  speakers: { mountPeople: 2, mountVoices: 2, mountSpeakerRow: 3, mountTurnActions: 4 },
  settings: { mountSettings: 3, mountModelStep: 2 },
  pendant: { mountPendantStatus: 2, mountPendantSettings: 2, mountPairingStep: 2 },
  setup: { needsSetup: 1, mountSetup: 2, mountHealth: 2, mountNotice: 2 },
};

test('main.js names the seven feature folders of plan 6.3, each exporting its contract', () => {
  assert.deepEqual(Object.keys(FEATURES).sort(), Object.keys(CONTRACT).sort());
  for (const [feature, functions] of Object.entries(CONTRACT)) {
    for (const [name, arity] of Object.entries(functions)) {
      assert.equal(typeof FEATURES[feature][name], 'function', `${feature}.${name}`);
      assert.equal(FEATURES[feature][name].length, arity, `${feature}.${name} takes ${arity} arguments`);
    }
  }
  assert.deepEqual(FEATURES.settings.SECTIONS, ['general', 'day-parts', 'transcription', 'audio', 'speakers', 'pendant', 'files', 'licences']);
});

test('every folder under features/ and every language pair under i18n/ is named in main.js', () => {
  const folders = fs.readdirSync(new URL('features/', UI), { withFileTypes: true }).filter(item => item.isDirectory()).map(item => item.name).sort();
  assert.deepEqual(folders, [...Object.keys(FEATURES), 'shell'].sort());
  const pairs = [...new Set(fs.readdirSync(new URL('i18n/', UI)).map(file => file.replace(/\.(en|es)\.js$/, '')))].sort();
  assert.deepEqual(pairs, Object.keys(DICTIONARIES).sort());
  for (const [name, pair] of Object.entries(DICTIONARIES)) assert.deepEqual(Object.keys(pair).sort(), ['en', 'es'], name);
});

// Each feature lane fills its own CSS, words, mounts and decisions, and tests them with a real
// app context; this file checks only what every lane shares: the names, the files, the routes,
// and the state a feature starts in (nothing selected, no recording open).
test('each feature has its own CSS file and language pair', () => {
  for (const feature of Object.keys(CONTRACT)) {
    assert.ok(fs.existsSync(new URL(`features/${feature}/${feature}.css`, UI)), `${feature}.css`);
    assert.ok(DICTIONARIES[feature], feature);
  }
});

test('the reader opens a recording through the route', () => {
  const went = [];
  FEATURES.reader.openRecording({ router: { navigate: route => went.push(route) } }, 12, { line: '340:12.5' });
  assert.deepEqual(went, [{ name: 'reader', id: 12, line: '340:12.5' }]);
  assert.deepEqual(FEATURES.library.currentSelection(), []);
  assert.equal(FEATURES.reader.currentRecording(), null);
});
