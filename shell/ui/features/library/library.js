// The library (L17 fills it): Recent with the day cards, the month calendar, the search bar
// and its results, multi-select with Delete and Undo, and the Deleted view (UI-2 to UI-5,
// UI-9). A stub from L16 (plan 6.3): the names and arguments below are the contract.
//
// Each mount draws into `host` and returns a region, `{ unmount() }`; `app` is the shell's
// context (features/shell/shell.js). The shell calls:
//   mountRecent(host, app)     the main column's Recent
//   mountCalendar(host, app)   the sidebar's month calendar
//   mountSearch(host, app)     the top bar's search: `host` holds the search field, marked
//                              `data-search-input`; keep that mark on whatever field you draw,
//                              as Cmd+F, Cmd+K and "/" focus it
//   mountDeleted(host, app)    the Deleted page (#/deleted)
// The export sheet calls currentSelection(): the ids of the recordings selected now.
// A recording opens at a line through reader.openRecording.
export { mountRecent } from './recent.js';
export { mountSearch } from './search.js';
export { mountCalendar } from './calendar.js';
export { mountDeleted } from './deleted.js';
export { currentSelection, refreshLibrary } from './model.js';
