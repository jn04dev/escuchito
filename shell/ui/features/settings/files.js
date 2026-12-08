// Files (UI-13): the export folder (the setting `transcripts_dir`, labelled "Export folder" since
// MIG-3: only exports go there; its precedence and its rule of staying apart from the home are
// the core's), the watched folders (`watch_folders`: new audio files there are imported), and the
// days before Deleted recordings move to the Mac Trash (`deleted_retention_days`: 7, 30, 90, or 0
// for never, or a custom 1 to 3,650). Folders come from the shell's picker (`choose_folder`) and
// show in Finder (`reveal_path`). The core refuses a change of either folder setting while it
// records or transcribes; the line under the setting says so. Each change saves at once.
import { createSaver, settingRow } from './form.js';
import { mountAppleAndPlaudGuides, mountUsbRecorders } from './devices-guides.js';
import { svgIcon } from '../../ui/dom.js';

const PRESETS = Object.freeze(['7', '30', '90', '0']);
const WHOLE = /^\d+$/;

export function mountFiles(body, ctx) {
  const { app, t, h, doc } = ctx;

  async function pick() {
    try {
      return await app.rpc.native('choose_folder');
    } catch (error) {
      app.toast(t('pickerFailed', { reason: error.message }), { kind: 'error' });
      return null;
    }
  }

  // The export folder.
  const exportPath = h('p', { class: 'folder-path' });
  const choose = h('button', { type: 'button', class: 'button', dataset: { action: 'choose-export-folder' } }, svgIcon(doc, 'folder'), t('chooseFolder'));
  const reveal = h('button', { type: 'button', class: 'button', dataset: { action: 'reveal-export-folder' } }, t('showInFinder'));
  const exportRow = settingRow(ctx, { key: 'transcripts_dir', label: t('exportFolder'), help: t('exportFolderHelp'), control: [exportPath, h('div', { class: 'setting-actions' }, choose, reveal)] });
  let exportFolder = '';
  const exportSaver = createSaver(ctx, 'transcripts_dir', exportRow.status, settings => {
    exportFolder = settings.transcripts_dir ?? '';
    exportPath.classList.toggle('folder-path-empty', !exportFolder);
    exportPath.replaceChildren(exportFolder || t('exportFolderUnset'));
    reveal.disabled = !exportFolder;
  });
  choose.addEventListener('click', async () => {
    const path = await pick();
    if (path) exportSaver.save({ transcripts_dir: path });
  });
  reveal.addEventListener('click', () => {
    if (exportFolder) app.rpc.native('reveal_path', { path: exportFolder }).catch(error => app.toast(t('pickerFailed', { reason: error.message }), { kind: 'error' }));
  });

  // The watched folders.
  const watched = h('ul', { class: 'watch-folders' });
  const add = h('button', { type: 'button', class: 'button', dataset: { action: 'add-watch-folder' } }, svgIcon(doc, 'folder'), t('addWatchFolder'));
  const watchRow = settingRow(ctx, { key: 'watch_folders', label: t('watchFolders'), help: t('watchFoldersHelp'), control: [watched, h('div', { class: 'setting-actions' }, add)] });
  // `folders` is the list the user last asked for: each Add or Remove builds on it at once, so a
  // second change made while the first is on its way keeps the first. The core's answer, or
  // after a refusal the list it holds, then replaces it.
  let folders = [];
  function drawFolders() {
    watched.replaceChildren(...(folders.length ? folders.map(folder => h('li', { class: 'watch-folder' },
      h('span', { class: 'folder-path' }, folder),
      h('button', { type: 'button', class: 'button', dataset: { action: 'remove-watch-folder' }, 'aria-label': t('removeWatchFolderNamed', { folder }),
        on: { click: () => saveFolders(folders.filter(one => one !== folder)) } }, t('remove'))))
      : [h('li', { class: 'watch-folder-none' }, t('watchFoldersNone'))]));
  }
  const watchSaver = createSaver(ctx, 'watch_folders', watchRow.status, settings => {
    folders = [...(settings.watch_folders ?? [])];
    drawFolders();
  });
  const saveFolders = next => { folders = next; drawFolders(); watchSaver.save({ watch_folders: next }); };
  const addWatchFolder = path => { if (path && !folders.includes(path)) saveFolders([...folders, path]); };
  add.addEventListener('click', async () => {
    const path = await pick();
    addWatchFolder(path);
  });

  const usb = mountUsbRecorders(ctx, pick);
  const guides = mountAppleAndPlaudGuides(ctx, { pick, addWatchFolder });

  // Days before Deleted goes to the Trash.
  const words = { 7: t('days7'), 30: t('days30'), 90: t('days90'), 0: t('trashNever') };
  const select = h('select', { id: 'settings-deleted-retention', 'aria-describedby': 'settings-help-deleted_retention_days' },
    PRESETS.map(value => h('option', { value }, words[value])), h('option', { value: 'custom' }, t('trashCustom')));
  const custom = h('input', { type: 'number', id: 'settings-deleted-days', min: '1', max: '3650', step: '1', inputmode: 'numeric' });
  const customBox = h('span', { class: 'custom-days with-unit' }, h('label', { class: 'visually-hidden', for: custom.id }, t('trashCustomDays')), custom, h('span', { class: 'unit' }, t('daysUnit')));
  const openDeleted = h('button', { type: 'button', class: 'button button-link', dataset: { action: 'open-deleted' }, on: { click: () => app.router.navigate({ name: 'deleted' }) } }, t('openDeleted'));
  const trashRow = settingRow(ctx, { key: 'deleted_retention_days', label: t('trashAfter'), labelFor: select.id, help: t('trashAfterHelp'), control: [select, customBox, h('div', { class: 'setting-actions' }, openDeleted)] });
  const trashSaver = createSaver(ctx, 'deleted_retention_days', trashRow.status, settings => {
    const days = String(settings.deleted_retention_days ?? 30);
    const preset = PRESETS.includes(days);
    select.value = preset ? days : 'custom';
    customBox.hidden = preset;
    custom.value = preset ? '' : days;
    custom.removeAttribute('aria-invalid');
  });
  select.addEventListener('change', () => {
    if (select.value !== 'custom') { customBox.hidden = true; trashSaver.save({ deleted_retention_days: Number(select.value) }); return; }
    customBox.hidden = false;
    trashSaver.editing(true);
    custom.focus();
  });
  custom.addEventListener('input', () => trashSaver.editing(true));
  custom.addEventListener('change', () => {
    const text = custom.value.trim();
    const days = WHOLE.test(text) ? Number(text) : NaN;
    if (days >= 1 && days <= 3650) { custom.removeAttribute('aria-invalid'); trashSaver.save({ deleted_retention_days: days }); return; }
    custom.setAttribute('aria-invalid', 'true');
    trashSaver.invalid(t('trashCustomInvalid'));
  });

  body.append(exportRow.row, watchRow.row, usb.row, guides.icloudRow, guides.plaudRow, trashRow.row);
  const sync = () => { exportSaver.sync(); watchSaver.sync(); usb.sync(); trashSaver.sync(); };
  sync();
  return { unmount: app.state.on(sync) };
}
