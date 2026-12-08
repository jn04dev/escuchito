import test from 'node:test';
import assert from 'node:assert/strict';
import { createI18n } from './i18n.js';

const dictionaries = {
  shell: { en: { hello: 'Hello {name}', only: 'English only' }, es: { hello: 'Hola {name}' } },
  library: { en: { recent: 'Recent' }, es: { recent: 'Recientes' } },
};

test('a module translates from its own dictionary in the language the core set', () => {
  const i18n = createI18n(dictionaries);
  const t = i18n.forModule('library');
  assert.equal(t('recent'), 'Recent');
  i18n.setLanguage('es');
  assert.equal(t('recent'), 'Recientes');
});

test('the language starts as English and ignores the system language until the core says', () => {
  const previous = globalThis.navigator;
  Object.defineProperty(globalThis, 'navigator', { value: { language: 'es-MX', languages: ['es-MX'] }, configurable: true });
  try {
    const i18n = createI18n(dictionaries);
    assert.equal(i18n.language(), 'en');
    assert.equal(i18n.forModule('library')('recent'), 'Recent');
  } finally {
    Object.defineProperty(globalThis, 'navigator', { value: previous, configurable: true });
  }
});

test('values fill the placeholders; a key missing in Spanish falls back to English, then to the key', () => {
  const i18n = createI18n(dictionaries);
  i18n.setLanguage('es');
  const t = i18n.forModule('shell');
  assert.equal(t('hello', { name: 'Ana' }), 'Hola Ana');
  assert.equal(t('only'), 'English only');
  assert.equal(t('nowhere'), 'nowhere');
  assert.equal(t('hello'), 'Hola ', 'a value not given reads as empty');
});

test('an unknown language reads as English, and listeners hear only real changes', () => {
  const i18n = createI18n(dictionaries);
  const heard = [];
  i18n.onChange(language => heard.push(language));
  assert.equal(i18n.setLanguage('fr'), 'en');
  i18n.setLanguage('es');
  i18n.setLanguage('es');
  i18n.setLanguage(undefined);
  assert.deepEqual(heard, ['es', 'en']);
});

test('the locale follows the language, for numbers and dates', () => {
  const i18n = createI18n(dictionaries);
  assert.equal(i18n.locale(), 'en-US');
  i18n.setLanguage('es');
  assert.equal(i18n.locale(), 'es-MX');
});

test('a module with no language files is refused at once, not at the first missing word', () => {
  assert.throws(() => createI18n(dictionaries).forModule('reader'), /no language files for reader/);
});
