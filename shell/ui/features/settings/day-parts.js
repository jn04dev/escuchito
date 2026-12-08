// Day parts (LIB-5): the four start times of Morning, Afternoon, Evening and Night. A day runs
// from the start of Morning to the next start of Morning; each part runs until the next one
// starts. A start is written HH:MM (H:MM is taken as 0H:MM). The four are checked here before
// they are sent, by the core's own rule (settings.py `_day_parts`: each later than the one
// before on the clock counted from Morning, so Night may start after midnight), so a start out
// of order stays in its field with the reason beside it and nothing is sent; the core checks
// again. Reset saves the defaults. The core regroups the library when the starts change.
import { createSaver, settingRow } from './form.js';
import { svgIcon } from '../../ui/dom.js';

export const DEFAULT_DAY_PARTS = Object.freeze(['04:00', '12:00', '17:00', '22:00']);
const PART_KEYS = Object.freeze(['morning', 'afternoon', 'evening', 'night']);
const HHMM = /^([01]\d|2[0-3]):[0-5]\d$/;
const minutes = start => Number(start.slice(0, 2)) * 60 + Number(start.slice(3));
const percent = value => `${Number(value.toFixed(3))}%`;

// null when the four starts are good; else 'format' or 'order'.
export function checkDayParts(parts) {
  if (!Array.isArray(parts) || parts.length !== 4 || !parts.every(part => typeof part === 'string' && HHMM.test(part))) return 'format';
  const offsets = parts.map(part => (minutes(part) - minutes(parts[0]) + 1440) % 1440);
  return offsets.some((offset, at) => at > 0 && offset <= offsets[at - 1]) ? 'order' : null;
}

const tidy = text => {
  const trimmed = String(text).trim();
  return /^\d:[0-5]\d$/.test(trimmed) ? `0${trimmed}` : trimmed;
};

export function mountDayParts(body, ctx) {
  const { app, t, h, doc } = ctx;
  const names = [t('morning'), t('afternoon'), t('evening'), t('night')];
  const inputs = names.map((_, at) => h('input', {
    type: 'text', id: `settings-day-part-${at}`, inputmode: 'numeric', autocomplete: 'off', spellcheck: 'false',
    maxlength: '5', placeholder: t('dayPartPlaceholder'), 'aria-describedby': `settings-day-part-range-${at} settings-help-day_parts`,
  }));
  const ranges = names.map((_, at) => h('span', { class: 'day-part-range', id: `settings-day-part-range-${at}` }));
  const bands = PART_KEYS.map(part => h('span', { class: `strip-part strip-${part}`, dataset: { part } }));
  const preview = h('div', { class: 'day-strip day-parts-preview', 'aria-hidden': 'true' }, bands);
  const ticks = h('div', { class: 'day-parts-ticks', 'aria-hidden': 'true' });
  const help = h('span', {});
  const reset = h('button', { type: 'button', class: 'button', dataset: { action: 'day-parts-reset' } }, svgIcon(doc, 'reset'), t('dayPartsReset'));
  const { row, status } = settingRow(ctx, {
    key: 'day_parts', group: true, label: t('dayParts'), help,
    control: h('div', { class: 'day-parts' },
      names.map((name, at) => h('div', { class: 'day-part' }, h('label', { for: inputs[at].id }, name), inputs[at], ranges[at])),
      h('div', { class: 'day-parts-preview-wrap' }, preview, ticks),
      h('div', { class: 'day-parts-actions' }, reset)),
  });

  function drawPreview(parts) {
    const starts = parts.map(minutes);
    const fromMorning = at => (((at - starts[0]) % 1440) + 1440) % 1440;
    const marks = [];
    bands.forEach((band, at) => {
      const left = fromMorning(starts[at]);
      const right = at === 3 ? 1440 : fromMorning(starts[at + 1]);
      const leftPct = (left / 1440) * 100;
      Object.assign(band.style, { left: percent(leftPct), width: percent(((right - left) / 1440) * 100) });
      marks.push({ label: parts[at], pct: leftPct, edge: at === 0 ? 'start' : 'mid' });
    });
    marks.push({ label: parts[0], pct: 100, edge: 'end' });
    ticks.replaceChildren(...marks.map(m => {
      const span = h('span', { class: `day-parts-tick day-parts-tick-${m.edge}` }, m.label);
      if (m.edge === 'mid') span.style.left = percent(m.pct);
      return span;
    }));
  }

  function show(parts) {
    inputs.forEach((input, at) => { input.value = parts[at]; input.removeAttribute('aria-invalid'); });
    ranges.forEach((range, at) => {
      range.replaceChildren(at === 3 ? t('untilNextMorning', { time: parts[0] }) : t('until', { time: parts[at + 1] }));
    });
    drawPreview(parts);
    help.replaceChildren(t('dayPartsHelp', { morning: parts[0] }));
    reset.disabled = parts.every((part, at) => part === DEFAULT_DAY_PARTS[at]);
  }
  const saver = createSaver(ctx, 'day_parts', status, settings => show(settings.day_parts ?? DEFAULT_DAY_PARTS));

  function commit(changed) {
    changed.value = tidy(changed.value);
    const parts = inputs.map(input => tidy(input.value));
    const problem = checkDayParts(parts);
    for (const input of inputs) input.removeAttribute('aria-invalid');
    if (problem) {
      changed.setAttribute('aria-invalid', 'true');
      saver.invalid(problem === 'format' ? t('dayPartsFormat') : t('dayPartsOrder'));
      return;
    }
    saver.save({ day_parts: parts });
  }
  for (const input of inputs) {
    input.addEventListener('input', () => saver.editing(true));
    input.addEventListener('change', () => commit(input));
  }
  reset.addEventListener('click', () => saver.save({ day_parts: [...DEFAULT_DAY_PARTS] }));

  show(DEFAULT_DAY_PARTS);
  body.append(row);
  saver.sync();
  return { unmount: app.state.on(() => saver.sync()) };
}
