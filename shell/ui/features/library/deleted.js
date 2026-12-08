// The Deleted page (#/deleted, UI-9, W32): what is in Deleted, by day as Recent shows it
// (library.days with `deleted`), with how long it stays before its files move to the Mac Trash
// (`deleted_retention_days`); a Restore on every row and for a selection (transcripts.batch);
// and Empty Deleted, which asks first, then moves them all now (transcripts.empty_deleted).
// When the last clean-up failed, its paragraph says so with the core's reason (W32:
// `status.trash.last_error`, as 0.2.10 showed it in Settings). The library's model reads what
// is in Deleted while the page is open (`model.deleted`); the page keeps its own selection,
// apart from Recent's.
import { libraryModel } from './model.js';
import { recordingsText, renderDay } from './day.js';
import { renderRow } from './row.js';
import { createSelection, renderSelectionBar } from './selection.js';
import { svgIcon } from '../../ui/dom.js';
import { openRecording } from '../reader/reader.js';
import { keepFocus, listKeys } from './list-keys.js';

export function mountDeleted(host, app) {
  const { h } = app;
  const t = app.i18n.forModule('library');
  const model = libraryModel(app);
  const selection = createSelection(() => render());

  const title = h('h2', { class: 'deleted-title' });
  const help = h('p', { class: 'deleted-help' });
  const problem = h('div', { class: 'deleted-problem' });
  const empty = h('button', { type: 'button', class: 'button button-danger', dataset: { action: 'empty-deleted' }, on: { click: () => confirmEmpty() } });
  const list = h('div', { class: 'deleted-days' });
  const bar = h('div', { class: 'selection-slot' });
  const root = h('section', { class: 'deleted' }, h('header', { class: 'deleted-header' }, h('div', {}, title, help), empty), problem, list, bar);
  host.replaceChildren(root);

  // A selected recording no longer in Deleted (restored elsewhere, say) leaves the selection.
  const shown = () => new Set(model.deleted.days.flatMap(day => Object.values(day.parts).flat().map(item => item.id)));
  const update = () => { selection.keep(shown()); render(); };

  async function restore(ids) {
    const done = await model.batch(ids, 'restore');
    if (!done.length) return;
    app.toast(done.length === 1 ? t('restoredOne') : t('restoredMany', { count: done.length }));
    model.refresh();
  }

  const count = () => app.state.status()?.trash?.deleted_count ?? model.deleted.days.reduce((sum, day) => sum + day.totals.recordings, 0);

  function confirmEmpty() {
    app.sheet({
      title: t('emptyDeletedTitle'),
      body: ({ h: make }) => [make('p', { class: 'confirm-text' }, t('emptyDeletedConfirm', { recordings: recordingsText(count(), t) })), make('p', { class: 'confirm-text' }, t('emptyDeletedWarning'))],
      actions: [{ id: 'cancel', label: t('cancel') }, { id: 'empty', label: t('moveToTrash'), kind: 'danger' }],
      onAction: id => { if (id === 'empty') emptyNow(); },
    });
  }

  async function emptyNow() {
    const result = await model.emptyDeleted();
    if (result === undefined) return;
    const { trashed = 0, failed = 0, errors = [], preserved_external: kept = 0 } = result ?? {};
    if (trashed) app.toast(trashed === 1 ? t('trashedOne') : t('trashedMany', { count: trashed }));
    if (failed) app.toast(t('trashFailed', { count: failed, error: errors[0]?.error ?? '' }), { kind: 'error' });
    if (kept) app.toast(t('externalKept', { count: kept }));
    model.refreshDeleted();
  }

  function retentionText() {
    const days = app.state.settings()?.deleted_retention_days;
    if (days === 0) return t('deletedKeptUntilEmptied');
    if (!Number.isInteger(days)) return t('deletedHelp');
    return days === 1 ? t('deletedKeptOneDay') : t('deletedKeptDays', { days });
  }

  const render = () => keepFocus(root, app.doc, draw);
  function draw() {
    const state = model.deleted;
    title.textContent = t('deletedTitle');
    help.textContent = retentionText();
    empty.replaceChildren(svgIcon(app.doc, 'trash'), t('emptyDeleted'));
    empty.disabled = state.loaded && !state.days.length;
    const error = app.state.status()?.trash?.last_error;
    problem.replaceChildren(...(error ? [h('p', { class: 'trash-error', role: 'alert' }, t('trashLastError', { error }))] : []));
    const ctx = { t, locale: app.i18n.locale(), today: state.today };
    const order = () => [...list.querySelectorAll('.recording')].map(node => Number(node.dataset.id));
    const openContextMenu = (item, event, rowEl) => {
      if (!app.contextMenu) return;
      const rect = rowEl.getBoundingClientRect?.();
      const x = event.clientX || (rect ? rect.left + 24 : 0);
      const y = event.clientY || (rect ? rect.bottom : 0);
      app.contextMenu({
        x, y,
        label: t('contextMenu'),
        items: [
          { id: 'open', label: t('contextOpen') },
          { id: 'restore', label: t('restore'), icon: 'restore', refocus: true },
        ],
        returnFocus: rowEl.querySelector('.recording-open'),
        onSelect: action => {
          if (action === 'open') openRecording(app, item.id);
          else if (action === 'restore') restore([item.id]);
        },
      });
    };
    const view = { h, t, ctx,
      selected: id => selection.ids.has(id),
      select: (id, on, event) => selection.select(id, on, { range: !!event?.shiftKey, order: order() }),
      open: id => openRecording(app, id),
      onContextMenu: openContextMenu };
    const row = item => renderRow(item, view, h('button', { type: 'button', class: 'button button-small', dataset: { action: 'restore', focus: `restore:${item.id}` },
      on: { click: () => restore([item.id]) } }, t('restore')));
    const more = state.nextBefore ? h('button', { type: 'button', class: 'button more', dataset: { action: 'more-days', focus: 'more-days' }, disabled: state.loadingEarlier,
      on: { click: () => model.loadEarlierDeleted() } }, t('moreDays')) : null;
    list.replaceChildren(...(state.loaded && !state.days.length ? [h('p', { class: 'deleted-empty' }, t('deletedEmpty'))]
      : [...state.days.map(day => renderDay(day, { h, t, ctx, row, dayParts: app.state.settings()?.day_parts })), more].filter(Boolean)));
    bar.replaceChildren(renderSelectionBar(selection, [
      { id: 'restore', label: t('restore'), icon: 'restore', run: ids => restore(ids) },
      { id: 'clear', label: t('clearSelection'), run: () => selection.clear() },
    ], { h, t, doc: app.doc }));
  }

  // The status push repeats; only a change of what this page shows from it redraws.
  let drawn = null;
  const onStatus = () => {
    const status = app.state.status();
    const key = JSON.stringify([status?.trash ?? null, status?.settings?.deleted_retention_days ?? null, status?.settings?.day_parts ?? null]);
    if (key !== drawn) { drawn = key; render(); }
  };
  const stops = [model.on(update), app.state.on(onStatus), app.i18n.onChange(render), listKeys(app, root, { selection })];
  stops.push(model.openDeleted());
  return { unmount() { for (const stop of stops) stop(); host.replaceChildren(); } };
}
