// The front end's entry (index.html loads it). It names every feature folder and every pair of
// language files once, up front (plan 6.3), and starts the shell, which lays out the window
// (UI-1) and mounts each feature into its place. A feature lane fills its own folder and never
// edits this file.
//
// How a feature plugs in: its entry file exports the functions of its contract (each stub's
// header lists them); the shell calls its mount functions with a host element and `app`, the
// shell's context (features/shell/shell.js describes it); a mount returns `{ unmount() }`.
// A feature reaches another only through those exported functions.
import * as library from './features/library/library.js';
import * as reader from './features/reader/reader.js';
import * as exportSheet from './features/export/export.js';
import * as speakers from './features/speakers/speakers.js';
import * as settings from './features/settings/settings.js';
import * as pendant from './features/pendant/pendant.js';
import * as setup from './features/setup/setup.js';
import shellEn from './i18n/shell.en.js';
import shellEs from './i18n/shell.es.js';
import libraryEn from './i18n/library.en.js';
import libraryEs from './i18n/library.es.js';
import readerEn from './i18n/reader.en.js';
import readerEs from './i18n/reader.es.js';
import exportEn from './i18n/export.en.js';
import exportEs from './i18n/export.es.js';
import speakersEn from './i18n/speakers.en.js';
import speakersEs from './i18n/speakers.es.js';
import settingsEn from './i18n/settings.en.js';
import settingsEs from './i18n/settings.es.js';
import pendantEn from './i18n/pendant.en.js';
import pendantEs from './i18n/pendant.es.js';
import setupEn from './i18n/setup.en.js';
import setupEs from './i18n/setup.es.js';
import { startShell } from './features/shell/shell.js';

export const FEATURES = Object.freeze({ library, reader, export: exportSheet, speakers, settings, pendant, setup });

export const DICTIONARIES = Object.freeze({
  shell: { en: shellEn, es: shellEs },
  library: { en: libraryEn, es: libraryEs },
  reader: { en: readerEn, es: readerEs },
  export: { en: exportEn, es: exportEs },
  speakers: { en: speakersEn, es: speakersEs },
  settings: { en: settingsEn, es: settingsEs },
  pendant: { en: pendantEn, es: pendantEs },
  setup: { en: setupEn, es: setupEs },
});

// In the webview, start; under `node --test` there is no document, and the tests start the
// shell themselves.
if (globalThis.document?.getElementById?.('app')) {
  startShell(globalThis, { features: FEATURES, dictionaries: DICTIONARIES });
}
