// Audio (UI-13): how long kept audio lives (AUD-1, `audio_retention_days`: 30, 90, 365 or
// null for forever; what expiry removes and keeps, AUD-5), the space it uses (AUD-8,
// `storage.usage`: kept audio, clips, and the audio 0.2 kept shown apart, AUD-10), the free space
// with the level under which Settings and the home warn (`disk_free_floor_gb`, 0 to 10,000 GB;
// the warning stops nothing), and the removal of 0.2's old models (old-models.js). The space is
// asked again when the library changes, after a new level and after a removal.
import { bytes } from './format.js';
import { createSaver, settingRow } from './form.js';
import { mountOldModels } from './old-models.js';

const RETENTION = Object.freeze([['30', 30], ['90', 90], ['365', 365], ['forever', null]]);
const NUMBER = /^\d+(?:[.,]\d+)?$/;

export function mountAudio(body, ctx) {
  const { app, t, h } = ctx;
  const locale = app.i18n.locale();
  let alive = true;

  const retentionWords = { 30: t('days30'), 90: t('days90'), 365: t('year1'), forever: t('forever') };
  const retention = h('select', { id: 'settings-audio-retention', 'aria-describedby': 'settings-help-audio_retention_days' },
    RETENTION.map(([value]) => h('option', { value }, retentionWords[value])));
  const retentionRow = settingRow(ctx, { key: 'audio_retention_days', label: t('keepAudio'), labelFor: retention.id, help: t('keepAudioHelp'), control: retention });
  const retentionSaver = createSaver(ctx, 'audio_retention_days', retentionRow.status, settings => {
    retention.value = RETENTION.find(([, days]) => days === settings.audio_retention_days)?.[0] ?? '30';
  });
  retention.addEventListener('change', () => retentionSaver.save({ audio_retention_days: RETENTION.find(([value]) => value === retention.value)[1] }));

  const space = h('div', { class: 'storage' });
  const spaceRow = settingRow(ctx, { key: 'storage', group: true, label: t('space'), control: space });

  const floor = h('input', { type: 'number', id: 'settings-disk-floor', min: '0', max: '10000', step: 'any', inputmode: 'decimal', 'aria-describedby': 'settings-help-disk_free_floor_gb' });
  const floorRow = settingRow(ctx, {
    key: 'disk_free_floor_gb', label: t('diskFloor'), labelFor: floor.id, help: t('diskFloorHelp'),
    control: h('span', { class: 'with-unit' }, floor, h('span', { class: 'unit' }, 'GB')),
  });
  // A new level changes the warning: the space is asked again once it is saved.
  const floorSaver = createSaver(ctx, 'disk_free_floor_gb', floorRow.status, settings => { floor.value = String(settings.disk_free_floor_gb); },
    { onSaved: () => { if (alive) loadSpace(); } });
  floor.addEventListener('input', () => floorSaver.editing(true));
  floor.addEventListener('change', () => {
    const text = floor.value.trim();
    const value = NUMBER.test(text) ? Number(text.replace(',', '.')) : NaN;
    if (value >= 0 && value <= 10000) floorSaver.save({ disk_free_floor_gb: value });
    else floorSaver.invalid(t('diskFloorInvalid'));
  });

  function drawSpace(usage) {
    const files = n => (n === 1 ? t('fileOne') : t('fileMany', { count: n }));
    const item = (label, part) => h('div', { class: 'storage-item' }, h('dt', {}, label), h('dd', {}, `${bytes(part?.bytes, locale)} · ${files(part?.files ?? 0)}`));
    const disk = usage.disk ?? {};
    // replaceChildren writes a null as the text "null": the warning is added only when due.
    const shown = [
      h('dl', { class: 'storage-list' }, item(t('keptAudio'), usage.kept), item(t('clips'), usage.clips), item(t('beforeUpgrade'), usage.before_upgrade)),
      h('p', { class: 'setting-help' }, t('beforeUpgradeHelp')),
      h('p', { class: 'storage-free' }, t('diskFree', { free: bytes(disk.free_bytes, locale), total: bytes(disk.total_bytes, locale) })),
    ];
    if (disk.low) {
      shown.push(h('p', { class: 'storage-low', role: 'alert' }, app.icon('warning'),
        t('diskLow', { free: bytes(disk.free_bytes, locale), floor: bytes((disk.floor_gb ?? 0) * 1e9, locale) })));
    }
    space.replaceChildren(...shown);
  }
  async function loadSpace() {
    let usage;
    try {
      usage = await app.call('storage.usage');
    } catch {
      return;   // the shell shows the refusal or the stopped core
    }
    if (alive) drawSpace(usage);
  }
  body.append(retentionRow.row, spaceRow.row, floorRow.row);
  const old = mountOldModels(body, ctx, { afterRemoval: loadSpace });

  const sync = () => { retentionSaver.sync(); floorSaver.sync(); };
  sync();
  loadSpace();
  const offState = app.state.on(sync);
  const offLibrary = app.on('library_changed', loadSpace);
  return {
    unmount() {
      alive = false;
      offState();
      offLibrary();
      old.unmount();
    },
  };
}
