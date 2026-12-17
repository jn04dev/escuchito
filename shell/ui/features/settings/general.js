// General (UI-13): the app's language and the appearance. The language is set apart from
// transcription in words: it changes the interface and new summaries, never a transcript
// (lesson L26). Each saves at once (form.js). Under the updates panel, the switch "Install
// updates automatically" (`auto_update_when_idle`, on by default): the core installs a verified
// update only when the app is idle.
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

  const autoToggle = h('input', { type: 'checkbox', id: 'settings-auto-update', role: 'switch', 'aria-describedby': 'settings-help-auto_update_when_idle' });
  const autoRow = settingRow(ctx, {
    key: 'auto_update_when_idle', label: t('autoUpdate'), labelFor: autoToggle.id, help: t('autoUpdateHelp'),
    control: h('span', { class: 'switch' }, autoToggle),
  });
  // An absent key reads as on, the core's default.
  const autoSaver = createSaver(ctx, 'auto_update_when_idle', autoRow.status, settings => { autoToggle.checked = settings.auto_update_when_idle !== false; });
  autoToggle.addEventListener('change', () => autoSaver.save({ auto_update_when_idle: autoToggle.checked }));

  body.append(languageRow.row, appearanceRow.row);
  const updates = mountUpdates(body, ctx);
  body.append(autoRow.row);
  const sync = () => { languageSaver.sync(); appearanceSaver.sync(); autoSaver.sync(); };
  sync();
  const off = app.state.on(sync);
  return { unmount() { off(); updates.unmount(); } };
}
