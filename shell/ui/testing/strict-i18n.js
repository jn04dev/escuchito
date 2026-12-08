// The strict translator for tests (UI-14). In the app a key a language lacks falls back to
// English, then to the key itself (core/i18n.js), so a gap shows as words; a test must never
// pass on that fallback. Here every read of a key the selected language's dictionary does not
// hold throws, naming the key and the file it is missing from. Every test that renders words
// translates through it: pass `strictDictionaries(DICTIONARIES)` where the app takes its
// dictionaries, or a `strictTranslator(DICTIONARIES, module, language)` where it takes a `t`.
import { createI18n } from '../core/i18n.js';

// Names a runtime may read on any object (a promise check, JSON, inspection); never keys.
const NOT_KEYS = new Set(['then', 'toJSON', 'constructor']);

function strictWords(module, language, words) {
  return new Proxy(words, {
    get(target, key, receiver) {
      if (typeof key === 'string' && !NOT_KEYS.has(key) && !Object.hasOwn(target, key)) {
        throw new Error(`no "${key}" in i18n/${module}.${language}.js`);
      }
      return Reflect.get(target, key, receiver);
    },
  });
}

export function strictDictionaries(dictionaries) {
  return Object.fromEntries(Object.entries(dictionaries).map(([module, pair]) => [module,
    Object.fromEntries(Object.entries(pair).map(([language, words]) => [language, strictWords(module, language, words)]))]));
}

export const strictI18n = dictionaries => createI18n(strictDictionaries(dictionaries));

export function strictTranslator(dictionaries, module, language = 'en') {
  const i18n = strictI18n(dictionaries);
  i18n.setLanguage(language);
  return i18n.forModule(module);
}
