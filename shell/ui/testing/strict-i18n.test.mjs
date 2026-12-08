import test from 'node:test';
import assert from 'node:assert/strict';
import { strictDictionaries, strictI18n, strictTranslator } from './strict-i18n.js';

const DICTIONARIES = { shell: { en: { close: 'Close', found: '{count} found', onlyEnglish: 'Only' }, es: { close: 'Cerrar', found: '{count} encontradas' } } };

test('a key both languages hold translates, placeholders filled', () => {
  assert.equal(strictTranslator(DICTIONARIES, 'shell')('close'), 'Close');
  assert.equal(strictTranslator(DICTIONARIES, 'shell', 'es')('found', { count: 2 }), '2 encontradas');
});

test('a key the selected language lacks throws, naming the file and the key: no fallback to English or to the key', () => {
  assert.throws(() => strictTranslator(DICTIONARIES, 'shell', 'es')('onlyEnglish'), /"onlyEnglish".*i18n\/shell\.es\.js/);
  assert.throws(() => strictTranslator(DICTIONARIES, 'shell')('missing'), /"missing".*i18n\/shell\.en\.js/);
});

test('the strict dictionaries follow a change of language, and still list their keys', () => {
  const i18n = strictI18n(DICTIONARIES);
  const t = i18n.forModule('shell');
  assert.equal(t('onlyEnglish'), 'Only');
  i18n.setLanguage('es');
  assert.throws(() => t('onlyEnglish'), /i18n\/shell\.es\.js/);
  assert.deepEqual(Object.keys(strictDictionaries(DICTIONARIES).shell.es), ['close', 'found']);
  assert.equal('close' in strictDictionaries(DICTIONARIES).shell.en, true);
});
