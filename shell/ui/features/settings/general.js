// General (UI-13): the app's language and the appearance. The language is set apart from
// transcription in words: it changes the interface and new summaries, never a transcript
// (lesson L26). Each saves at once (form.js).
import { createSaver, settingRow } from './form.js';
import { mountUpdates } from './updates.js';

const APPEARANCES = Object.freeze(['system', 'light', 'dark']);

export function mountGeneral(body, ctx) {
  const { app, t, h } = ctx;

  const language = h('select', { id: 'settings-language', 'aria-describedby': 'settings-help-language' },
    h('option', { value: 'en' }, t('languageEnglish')),
    h('option', { value: 'es' }, t('languageSpanish')));
  const languageRow = settingRow(ctx, { key: 'language', label: t('language'), labelFor: 'settings-language', help: t('languageHelp'), control: language });

  const appearanceWords = { system: t('appearanceSystem'), light: t('appearanceLight'), dark: t('appearanceDark') };
  const radios = APPEARANCES.map(value => Object.assign(h('input', { type: 'radio', name: 'settings-appearance', id: `settings-appearance-${value}`, value }), { value }));
  const appearanceRow = settingRow(ctx, {
    key: 'appearance', group: true, label: t('appearance'), help: t('appearanceHelp'),
    control: h('div', { class: 'segmented' }, radios.map((radio, at) =>
      h('label', { class: 'segment', for: radio.id }, radio, h('span', {}, appearanceWords[APPEARANCES[at]])))),
  });

  const languageSaver = createSaver(ctx, 'language', languageRow.status, settings => { language.value = settings.language; });
  const appearanceSaver = createSaver(ctx, 'appearance', appearanceRow.status, settings => {
    for (const radio of radios) radio.checked = radio.value === settings.appearance;
  });
  language.addEventListener('change', () => languageSaver.save({ language: language.value }));
  for (const radio of radios) radio.addEventListener('change', () => { if (radio.checked) appearanceSaver.save({ appearance: radio.value }); });

  body.append(languageRow.row, appearanceRow.row);
  const updates = mountUpdates(body, ctx);
  const sync = () => { languageSaver.sync(); appearanceSaver.sync(); };
  sync();
  const off = app.state.on(sync);
  return { unmount() { off(); updates.unmount(); } };
}
