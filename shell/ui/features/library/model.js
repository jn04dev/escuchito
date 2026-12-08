// The library's state, one per window (`libraryModel(app)`): what Recent, the calendar, the
// search bar and Deleted show, read from the core and kept current. The views draw from it and
// call its actions; it alone calls the core's library methods.
//
//   model.recent      { days, nextBefore, today, loaded, loadingEarlier, earlierFailed }:
//                     library.days, page by page (`loadEarlier()` adds the next), so a long
//                     library renders in windows; `earlierFailed` until the list is read again
//                     after a page failed
//   model.deleted     the same for what is in Deleted (library.days with `deleted`), read only
//                     while the Deleted page is open: `openDeleted()` reads it and keeps it
//                     current until the close it returns; `loadEarlierDeleted()` adds the next
//                     page, `refreshDeleted()` reads it again
//   model.emptyDeleted()   transcripts.empty_deleted: the core's answer, or undefined when it
//                     refused (the shell shows its reason, W33)
//   model.query       the search's text: the route's (#/search/<text>), kept while the reader
//                     is open over the results, cleared by the home route
//   model.search      { text, answer, loaded, loadingMore }: library.search for the query, its
//                     pages merged (`loadMoreResults()` adds the next)
//   model.setQuery(text)   search for `text` (or go home when it is blank), through the route
//   model.calendar    { month, answer }: library.calendar for the month shown ("YYYY-MM"; this
//                     month at start); `showMonth(month)` moves it
//   model.putDate(day)   UI-3: a calendar day into the search bar, in place of the search's
//                     date when it has one, its words and person kept
//   model.showNoSpeech   LIB-6's switch, "Show recordings with no speech" (off at start; the
//                     window keeps it, the core has no setting for it)
//   model.setShowNoSpeech(on)
//   model.retryPart(segmentId)   W15: a failed part, again (library.retry_part)
//   model.selection   Recent's selection (UI-9; selection.js `createSelection`)
//   model.deleteSelected()   the selection to Deleted (transcripts.batch), with an Undo toast
//   model.batch(ids, action)   transcripts.batch: the ids it moved (Deleted restores with it)
//   model.on(fn)      fn() after any change; returns an unsubscribe
//
// Replies can land out of order (a refresh asked while another is on its way), so each kind
// of read keeps a count of its full reads and applies only the newest one's reply. A next page
// never outdates a full read: it is joined only onto the list it was read for, while no full
// read has been asked since; the newest full read ends the paging, whatever its answer.

import { createSelection } from './selection.js';

const models = new WeakMap();
const PAGE_DAYS = 14;
const MAX_DAYS = 366;      // library.days' own limit
const PAGE_RESULTS = 50;
const MAX_RESULTS = 200;   // library.search's own limit
const UNDO_MS = 10_000;   // the Undo toast stays this long
const NO_SEARCH = Object.freeze({ text: '', answer: null, loaded: false, loadingMore: false });

let current = null;   // the window's model: the export sheet asks it for the selection

export function libraryModel(app) {
  if (!models.has(app)) models.set(app, createModel(app));
  current = models.get(app);
  return current;
}

export const currentSelection = () => (current ? [...current.selection.ids] : []);
export const refreshLibrary = app => { models.get(app)?.refresh(); };

// What a search's pages hold: passages, or for a date alone (no words, no person) recordings.
function shownCount(answer) {
  const recordings = (answer?.days ?? []).flatMap(day => day.recordings);
  return answer?.words?.length || answer?.person ? recordings.reduce((sum, r) => sum + r.passages.length, 0) : recordings.length;
}

// A next page of results joined to those shown: a day or a recording the two pages share
// stays one entry, its passages in order.
function merged(answer, page) {
  const days = answer.days.map(day => ({ ...day, recordings: day.recordings.map(r => ({ ...r, passages: [...r.passages] })) }));
  for (const day of page.days) {
    const same = days.find(one => one.day === day.day);
    if (!same) { days.push(day); continue; }
    for (const recording of day.recordings) {
      const known = same.recordings.find(one => one.id === recording.id);
      if (known) known.passages.push(...recording.passages);
      else same.recordings.push(recording);
    }
  }
  return { ...answer, days, next_offset: page.next_offset };
}

const NO_DAYS = Object.freeze({ days: [], nextBefore: null, today: null, loaded: false, loadingEarlier: false, earlierFailed: false });

// One list of days from library.days (`params()` says which: Recent's or Deleted's), page by
// page. `refresh()` reads it again, as many days as are loaded (the first page at least), so a
// refresh keeps the window the user scrolled to, and says whether its answer was the newest;
// `earlier()` adds the next page; `reset()` empties it and outdates every read on its way.
function pagedDays(read, params, changed) {
  let asked = 0;
  const list = {
    state: NO_DAYS,
    reset() { asked += 1; list.state = NO_DAYS; },
    async refresh() {
      const mine = ++asked;
      const limit = Math.min(MAX_DAYS, Math.max(PAGE_DAYS, list.state.days.length));
      const answer = await read('library.days', { ...params(), limit });
      if (mine !== asked) return false;
      list.state = answer === undefined ? { ...list.state, loadingEarlier: false }
        : { days: answer.days, nextBefore: answer.next_before, today: answer.today, loaded: true, loadingEarlier: false, earlierFailed: false };
      return true;
    },
    async earlier() {
      const { days, nextBefore, loadingEarlier } = list.state;
      if (!nextBefore || loadingEarlier) return;
      const base = asked;
      list.state = { ...list.state, loadingEarlier: true };
      const answer = await read('library.days', { ...params(), before: nextBefore, limit: PAGE_DAYS });
      if (base !== asked || list.state.days !== days) return;   // a full read owns the list now
      const have = new Set(days.map(day => day.day));
      list.state = answer === undefined ? { ...list.state, loadingEarlier: false, earlierFailed: true }
        : { ...list.state, days: [...days, ...answer.days.filter(day => !have.has(day.day))], nextBefore: answer.next_before, loadingEarlier: false, earlierFailed: false };
      changed();
    },
  };
  return list;
}

function createModel(app) {
  const t = app.i18n.forModule('library');
  const listeners = new Set();
  const asks = { search: 0, calendar: 0 };
  const recentDays = pagedDays(read, () => ({ show_no_speech: model.showNoSpeech }), () => changed());
  const deletedDays = pagedDays(read, () => ({ deleted: true }), () => changed());
  let deletedOpen = 0;   // Deleted pages open: Deleted is read only while one is
  const model = {
    get recent() { return recentDays.state; },
    get deleted() { return deletedDays.state; },
    query: '',
    search: NO_SEARCH,
    calendar: { month: null, answer: null },
    showNoSpeech: false,
    selection: createSelection(() => changed()),
    on(fn) { listeners.add(fn); return () => listeners.delete(fn); },
    async deleteIds(ids) {
      const target = [...new Set(ids)];
      if (!target.length) return [];
      const done = await batch(target, 'delete');
      if (!done.length) return [];
      const removed = new Set(done);
      model.selection.keep(new Set([...model.selection.ids].filter(id => !removed.has(id))));
      refresh();
      if (deletedOpen) loadDeleted();
      const count = done.length;
      const toast = app.toast(count === 1 ? t('movedOne') : t('movedMany', { count }), { timeout: UNDO_MS });
      const undo = app.h('button', { type: 'button', class: 'button button-small toast-undo', dataset: { action: 'undo' },
        on: { click: async () => {
          toast.dismiss();
          const back = await batch(done, 'restore');
          if (back.length) {
            refresh();
            if (deletedOpen) loadDeleted();
            app.toast(back.length === 1 ? t('restoredOne') : t('restoredMany', { count: back.length }));
          }
        } } }, t('undo'));
      toast.element.insertBefore(undo, toast.element.querySelector('.toast-dismiss'));
      return done;
    },
    deleteSelected() {
      return model.deleteIds([...model.selection.ids]);
    },
    refresh() {
      refresh();
      if (deletedOpen) loadDeleted();
    },
    setQuery(text) {
      const value = String(text ?? '');
      app.router.navigate(value.trim() ? { name: 'search', text: value } : { name: 'home' });
    },
    async retryPart(segmentId) {
      try {
        await app.call('library.retry_part', { segment_id: segmentId });
        app.toast(t('retryQueued'));
      } catch {
        // refused: the shell shows the core's reason (W33)
      }
    },
    putDate(day) {
      const text = model.query;
      const date = model.search.text === text ? model.search.answer?.understood?.find(part => part.kind === 'date') : null;
      if (date) {
        const chars = Array.from(text);
        chars.splice(date.start, date.end - date.start, ...Array.from(day));
        model.setQuery(chars.join(''));
      } else {
        model.setQuery(text.trim() ? `${day} ${text.trim()}` : day);
      }
    },
    showMonth(month) {
      model.calendar = { ...model.calendar, month };
      loadCalendar();
    },
    batch: (ids, action) => batch(ids, action),
    loadEarlier: () => recentDays.earlier(),
    loadMoreResults: () => loadMoreResults(),
    openDeleted() {
      deletedOpen += 1;
      deletedDays.reset();
      changed();
      loadDeleted();
      let open = true;
      return () => { if (open) { open = false; deletedOpen -= 1; } };
    },
    loadEarlierDeleted: () => deletedDays.earlier(),
    refreshDeleted: () => loadDeleted(),
    async emptyDeleted() {
      try {
        return await app.call('transcripts.empty_deleted');
      } catch {
        return undefined;
      }
    },
    setShowNoSpeech(on) {
      if (model.showNoSpeech === !!on) return;
      model.showNoSpeech = !!on;
      changed();
      refresh();
    },
  };
  const changed = () => { for (const fn of [...listeners]) fn(); };
  // A selected recording no longer in what is shown (moved to Deleted elsewhere, say) leaves
  // the selection.
  const shownIds = () => new Set([...model.recent.days, ...(model.search.answer?.days ?? [])]
    .flatMap(day => (day.parts ? Object.values(day.parts).flat() : day.recordings)).map(item => item.id));
  const pruned = () => { model.selection.keep(shownIds()); changed(); };

  // transcripts.batch for `ids`; the ids it did. A refusal of the whole call shows the core's
  // reason (the shell's toast, W33); a refusal of some shows how many and the first reason.
  async function batch(ids, action) {
    let answer;
    try {
      answer = await app.call('transcripts.batch', { ids, action });
    } catch {
      return [];
    }
    const failed = (answer.results ?? []).filter(result => !result.ok);
    const error = failed[0]?.error ?? '';
    if (failed.length) app.toast(failed.length === 1 ? t('batchFailedOne', { error }) : t('batchFailedMany', { count: failed.length, error }), { kind: 'error' });
    return (answer.results ?? []).filter(result => result.ok).map(result => result.id);
  }

  // Ask the core quietly (no toast): a read that fails leaves what is shown.
  async function read(method, params) {
    try {
      return await app.rpc.call(method, params);
    } catch {
      return undefined;
    }
  }

  async function loadRecent() {
    if (await recentDays.refresh()) pruned();
  }

  async function loadDeleted() {
    if (await deletedDays.refresh()) changed();
  }

  // The search for the query; `keep` (a refresh) reads as many results as are shown.
  async function runSearch({ keep = false } = {}) {
    const text = model.query;
    const asked = ++asks.search;
    if (!text.trim()) { model.search = NO_SEARCH; changed(); return; }
    const limit = keep && model.search.text === text ? Math.min(MAX_RESULTS, Math.max(PAGE_RESULTS, shownCount(model.search.answer))) : PAGE_RESULTS;
    const answer = await read('library.search', { text, show_no_speech: model.showNoSpeech, limit });
    if (asked !== asks.search) return;
    model.search = answer === undefined ? { ...model.search, loadingMore: false } : { text, answer, loaded: true, loadingMore: false };
    pruned();
  }

  // The next page of results, for the search shown: none while a new search is on its way.
  async function loadMoreResults() {
    const { answer, loadingMore, text } = model.search;
    if (answer?.next_offset == null || loadingMore || text !== model.query) return;
    const base = asks.search;
    model.search = { ...model.search, loadingMore: true };
    const page = await read('library.search', { text, show_no_speech: model.showNoSpeech, offset: answer.next_offset, limit: PAGE_RESULTS });
    if (base !== asks.search || model.search.answer !== answer) return;   // a full read owns the results now
    model.search = { ...model.search, answer: page === undefined ? answer : merged(answer, page), loadingMore: false };
    changed();
  }

  async function loadCalendar() {
    const asked = ++asks.calendar;
    const answer = await read('library.calendar', { month: model.calendar.month, show_no_speech: model.showNoSpeech });
    if (asked !== asks.calendar || answer === undefined) return;
    model.calendar = { month: answer.month, answer };
    changed();
  }

  function refresh() {
    loadRecent();
    loadCalendar();
    if (model.query.trim()) runSearch({ keep: true });
  }

  // The route holds the search: #/search/<text> sets it, home clears it, and any other route
  // (the reader over the results, a page) leaves it as it was.
  function follow(route) {
    const text = route?.name === 'search' ? String(route.text ?? '') : route?.name === 'home' ? '' : null;
    if (text === null || text === model.query) return;
    model.query = text;
    changed();
    runSearch();
  }

  // What is shown is read again when the library changes (library_changed) and when the day
  // parts change in settings (the core regroups at its next read, SAT-15). The status push
  // repeats; only a change of the parts counts.
  let dayParts = null;
  app.on('library_changed', () => { refresh(); if (deletedOpen) loadDeleted(); });
  app.state.on(() => {
    const parts = JSON.stringify(app.state.settings()?.day_parts ?? null);
    if (dayParts !== null && parts !== dayParts) refresh();
    dayParts = parts;
  });
  app.router.on(follow);

  loadRecent();
  loadCalendar();
  follow(app.router.current());
  return model;
}
