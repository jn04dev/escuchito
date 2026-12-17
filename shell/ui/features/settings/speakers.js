// Speakers (UI-13): the switch "Suggest names for voices I have named" (SPK-9, `suggest_names`,
// off by default) with the plain words the spec asks beside it; "Auto-match voices I know well"
// (v1.3, `auto_approve_speakers`, off by default); the clustering threshold
// (SPK-14, `speaker_threshold`: 0.7 to 1.1, default 0.8; it applies from the next labelling job,
// and recordings already labelled do not change: SPK-T); and the people with their saved
// voices (people.js: SPK-8, SPK-16).
import { createSaver, settingRow } from './form.js';
import { svgIcon } from '../../ui/dom.js';
import { mountPeople } from './people.js';

export const DEFAULT_THRESHOLD = 0.8;

export function mountSpeakers(body, ctx) {
  const { app, t, h, doc } = ctx;
  const decimals = new Intl.NumberFormat(app.i18n.locale(), { minimumFractionDigits: 2, maximumFractionDigits: 2 });

  const toggle = h('input', { type: 'checkbox', id: 'settings-suggest-names', role: 'switch', 'aria-describedby': 'settings-help-suggest_names' });
  const suggestRow = settingRow(ctx, {
    key: 'suggest_names', label: t('suggestNames'), labelFor: toggle.id, help: t('suggestNamesHelp'),
    control: h('span', { class: 'switch' }, toggle),
  });
  const suggestSaver = createSaver(ctx, 'suggest_names', suggestRow.status, settings => { toggle.checked = settings.suggest_names === true; });
  toggle.addEventListener('change', () => suggestSaver.save({ suggest_names: toggle.checked }));

  // v1.3: auto-match (`auto_approve_speakers`, off by default). It acts only while Suggest names
  // is on (the core's voiceprint step does no voice work otherwise), so it is shown disabled then.
  const autoToggle = h('input', { type: 'checkbox', id: 'settings-auto-approve', role: 'switch', 'aria-describedby': 'settings-help-auto_approve_speakers' });
  const autoRow = settingRow(ctx, {
    key: 'auto_approve_speakers', label: t('autoApprove'), labelFor: autoToggle.id, help: t('autoApproveHelp'),
    control: h('span', { class: 'switch' }, autoToggle),
  });
  const autoSaver = createSaver(ctx, 'auto_approve_speakers', autoRow.status, settings => {
    autoToggle.checked = settings.auto_approve_speakers === true;
    autoToggle.disabled = settings.suggest_names !== true;
  });
  autoToggle.addEventListener('change', () => autoSaver.save({ auto_approve_speakers: autoToggle.checked }));

  const slider = h('input', { type: 'range', id: 'settings-speaker-threshold', min: '0.7', max: '1.1', step: '0.01', 'aria-describedby': 'settings-help-speaker_threshold' });
  const shown = h('output', { class: 'threshold-value', for: slider.id });
  const reset = h('button', { type: 'button', class: 'button', dataset: { action: 'threshold-reset' } }, svgIcon(doc, 'reset'), t('thresholdReset'));
  const thresholdRow = settingRow(ctx, {
    key: 'speaker_threshold', label: t('threshold'), labelFor: slider.id, help: t('thresholdHelp'),
    control: h('div', { class: 'threshold' },
      h('span', { class: 'threshold-end' }, t('thresholdApart')), slider, h('span', { class: 'threshold-end' }, t('thresholdJoined')), shown, reset),
  });
  const showValue = value => {
    shown.replaceChildren(decimals.format(value));
    slider.setAttribute('aria-valuetext', decimals.format(value));
  };
  const thresholdSaver = createSaver(ctx, 'speaker_threshold', thresholdRow.status, settings => {
    const value = Number(settings.speaker_threshold ?? DEFAULT_THRESHOLD);
    slider.value = String(value);
    showValue(value);
    reset.disabled = value === DEFAULT_THRESHOLD;
  });
  slider.value = String(DEFAULT_THRESHOLD);
  showValue(DEFAULT_THRESHOLD);
  reset.disabled = true;
  slider.addEventListener('input', () => { thresholdSaver.editing(true); showValue(Number(slider.value)); });
  slider.addEventListener('change', () => thresholdSaver.save({ speaker_threshold: Number(slider.value) }));
  reset.addEventListener('click', () => thresholdSaver.save({ speaker_threshold: DEFAULT_THRESHOLD }));

  body.append(suggestRow.row, autoRow.row, thresholdRow.row);
  const people = mountPeople(body, ctx);
  const sync = () => { suggestSaver.sync(); autoSaver.sync(); thresholdSaver.sync(); };
  sync();
  const off = app.state.on(sync);
  return { unmount() { off(); people.unmount(); } };
}
