// Recent, the main column's list (UI-2, LIB-3, UI-17): the library's days, newest first, each a
// day block (day.js), under a header with LIB-6's switch; while there is a search, its results
// in their place (results.js). Above the days, the work in progress: the parts the core's
// queue holds (status `queue`) that are waiting or being transcribed, for recordings not listed
// yet, and a failed part of the recording still open (status `session`), which has no row yet.
// A listed recording carries its own parts' state on its row, W15's failed part and its Retry
// among them (row.js); a failed part of a recording not listed (in Deleted, older than the days
// shown, hidden by the switch) is not work in progress, and is not shown. An empty library says
// so plainly.
import { libraryModel } from './model.js';
import { renderDay } from './day.js';
import { isRecordingInProgress, partsBySession, renderRow, renderWork } from './row.js';
import { cutPart, renderResults } from './results.js';
import { currentRecording, openRecording } from '../reader/reader.js';
import { renderSelectionBar } from './selection.js';
import { openExportSheet } from '../export/export.js';
import { keepFocus, listKeys } from './list-keys.js';

export function mountRecent(host, app) {
  const { h } = app;
  const t = app.i18n.forModule('library');
  const model = libraryModel(app);
  const list = h('div', { class: 'recent-days' });
  const work = h('div', { class: 'recent-work' });
  const noSpeech = h('input', { type: 'checkbox', role: 'switch', dataset: { action: 'show-no-speech' },
    on: { change: () => model.setShowNoSpeech(noSpeech.checked) } });
  const noSpeechLabel = h('span', {});
  const title = h('h2', { class: 'recent-title' });
  const header = h('header', { class: 'recent-header' }, title, h('label', { class: 'switch' }, noSpeech, noSpeechLabel));
  const selectionBar = h('div', { class: 'selection-slot' });
  host.replaceChildren(header, work, list, selectionBar);

  const setSearching = active => {
    const root = app.doc.querySelector('.app');
    if (!root) return;
    if (active) root.setAttribute('data-searching', '');
    else root.removeAttribute('data-searching');
  };

  const render = () => keepFocus(host, app.doc, draw);
  function draw() {
    const searching = !!model.query.trim();
    setSearching(searching);
    title.textContent = searching ? t('resultsTitle') : t('recentTitle');
    noSpeechLabel.textContent = t('showNoSpeech');
    noSpeech.checked = model.showNoSpeech;
    const ctx = { t, locale: app.i18n.locale(), today: model.recent.today };
    const parts = partsBySession(app.state.status()?.queue);
    const closeIfDeleted = ids => {
      const openNow = currentRecording();
      if (openNow != null && ids.includes(openNow)) {
        app.router.navigate(model.query.trim() ? { name: 'search', text: model.query } : { name: 'home' });
      }
    };
    const deleteIds = async ids => {
      const done = await model.deleteIds(ids);
      if (done.length) closeIfDeleted(done);
    };
    const openContextMenu = (item, event, rowEl) => {
      if (!app.contextMenu) return;
      const inProgress = isRecordingInProgress(item, parts);
      const selectedCount = model.selection.ids.size;
      const items = [
        { id: 'open', label: t('contextOpen') },
        { id: 'delete', label: t('deleteSelected'), icon: 'trash', kind: 'danger', refocus: true, disabled: inProgress, title: inProgress ? t('deleteInProgress') : '' },
      ];
      if (selectedCount > 1 && model.selection.ids.has(item.id)) {
        items.push({ id: 'delete-selected', label: t('deleteCountSelected', { count: selectedCount }), icon: 'trash', kind: 'danger', refocus: true });
      }
      const rect = rowEl.getBoundingClientRect?.();
      const x = event.clientX || (rect ? rect.left + 24 : 0);
      const y = event.clientY || (rect ? rect.bottom : 0);
      app.contextMenu({
        x, y,
        label: t('contextMenu'),
        items,
        returnFocus: rowEl.querySelector('.recording-open'),
        onSelect: action => {
          if (action === 'open') openRecording(app, item.id);
          else if (action === 'delete') deleteIds([item.id]);
          else if (action === 'delete-selected') deleteIds([...model.selection.ids]);
        },
      });
    };
    selectionBar.replaceChildren(renderSelectionBar(model.selection, [
      { id: 'export', label: t('exportSelected'), icon: 'export', run: ids => openExportSheet(app, ids) },
      { id: 'delete', label: t('deleteSelected'), icon: 'trash', kind: 'danger', run: () => deleteIds([...model.selection.ids]) },
      { id: 'clear', label: t('clearSelection'), run: () => model.selection.clear() },
    ], { h, t, doc: app.doc }));
    // The rows in the order shown: a Shift-click selects the range between two of them.
    const order = () => [...list.querySelectorAll('.recording')].map(node => Number(node.dataset.id));
    const view = { h, t, ctx, parts, icon: app.icon, retryPart: id => model.retryPart(id),
      selected: id => model.selection.ids.has(id),
      select: (id, on, event) => model.selection.select(id, on, { range: !!event?.shiftKey, order: order() }),
      open: id => openRecording(app, id),
      onContextMenu: openContextMenu };
    const row = item => renderRow(item, view);
    const dayParts = app.state.settings()?.day_parts;
    const { days, loaded } = model.recent;
    const listedIds = new Set(days.flatMap(day => Object.values(day.parts).flat().map(item => item.id)));
    const open = app.state.status()?.session?.id;
    const inProgress = part => part.status === 'captured' || part.status === 'transcribing' || (part.status === 'failed' && part.session_id === open);
    work.replaceChildren(...[renderWork([...parts].filter(([session]) => !listedIds.has(session)).flatMap(([, rows]) => rows.filter(inProgress)), view)].filter(Boolean));
    if (model.query.trim()) {
      list.replaceChildren(renderResults(model.search, { ...view, dayParts,
        open: (id, line) => openRecording(app, id, { line }),
        removeChip: part => model.setQuery(cutPart(model.search.text, part)),
        more: () => model.loadMoreResults() }));
      return;
    }
    if (loaded && !days.length) {
      list.replaceChildren(h('div', { class: 'recent-empty' }, h('p', { class: 'empty-title' }, t('emptyTitle')), h('p', { class: 'empty-body' }, t('emptyBody'))));
      return;
    }
    list.replaceChildren(...days.map(day => renderDay(day, { h, t, ctx, row, dayParts })), ...[moreButton()].filter(Boolean));
  }

  // The next window of days: on a press, or when the button scrolls into view. After a page
  // failed, only on a press until the list is read again, so a button that stays in view does
  // not ask again and again.
  const Observer = app.doc.defaultView?.IntersectionObserver;
  const observer = Observer ? new Observer(entries => { if (!model.recent.earlierFailed && entries.some(entry => entry.isIntersecting)) model.loadEarlier(); }) : null;
  function moreButton() {
    observer?.disconnect();
    if (!model.recent.nextBefore) return null;
    const button = h('button', { type: 'button', class: 'button more', dataset: { action: 'more-days', focus: 'more-days' }, disabled: model.recent.loadingEarlier,
      on: { click: () => model.loadEarlier() } }, t('moreDays'));
    observer?.observe(button);
    return button;
  }

  // The status push repeats; only a change of what Recent draws from it (the day parts, the
  // queue's parts, the recording still open) redraws.
  let drawn = null;
  const onStatus = () => {
    const status = app.state.status();
    const key = JSON.stringify([status?.settings?.day_parts ?? null, status?.queue ?? null, status?.session?.id ?? null]);
    if (key !== drawn) { drawn = key; render(); }
  };
  const stops = [model.on(render), app.i18n.onChange(render), app.state.on(onStatus),
    listKeys(app, host, { selection: model.selection, escape: () => { if (!model.query.trim()) return false; model.setQuery(''); return true; } })];
  render();
  return { unmount() { setSearching(false); for (const stop of stops) stop(); observer?.disconnect(); host.replaceChildren(); } };
}
