// The interface language (UI-14). Every label exists in English and Spanish, one pair of
// language files per module: `i18n/<module>.en.js` and `i18n/<module>.es.js`, each a default
// export of key to text. `lint.mjs` checks that the pair has the same keys and that every
// key a module translates is in its module's pair. (The lint reads every call of `t` with a
// quoted key, comments included, so a comment never shows such a call.)
//
// The language comes from the core's settings (`settings.language`), never from the system:
// the shell calls `setLanguage` with it on every status. Until then it is English.

export const LANGUAGES = Object.freeze(['en', 'es']);
const LOCALES = Object.freeze({ en: 'en-US', es: 'es-MX' });

// `{name}` in a text is replaced by `values.name`; a value not given reads as empty.
export function fill(text, values = {}) {
  return String(text).replace(/\{(\w+)\}/g, (_, name) => (values[name] ?? ''));
}

export function createI18n(dictionaries) {
  let language = 'en';
  const listeners = new Set();
  return {
    language: () => language,
    locale: () => LOCALES[language],
    // Returns the language now in force; an unknown value reads as English.
    setLanguage(value) {
      const next = LANGUAGES.includes(value) ? value : 'en';
      if (next !== language) {
        language = next;
        for (const listener of [...listeners]) listener(language);
      }
      return language;
    },
    // A translator bound to one module's pair. A key missing in Spanish falls back to the
    // English text, then to the key itself, so a gap shows as words, never as a blank.
    forModule(name) {
      const pair = dictionaries[name];
      if (!pair?.en || !pair?.es) throw new Error(`no language files for ${name}`);
      return (key, values) => fill(pair[language][key] ?? pair.en[key] ?? key, values);
    },
    onChange(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
}
