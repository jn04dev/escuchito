// The search bar in the top bar (UI-4). It is the shell's field, marked `data-search-input`
// (Cmd+F, Cmd+K and "/" focus it), and the route holds what it searches: typing searches after
// a short pause, Enter at once, Esc clears it and Recent comes back. The text goes to the core
// as typed: the core understands dates, a person and words (library.search), and the results
// show the chips of what it understood (results.js). A calendar day put in the bar is a search
// like any other (calendar.js).
import { libraryModel } from './model.js';

const PAUSE = 250;   // ms after the last key before a search runs

export function mountSearch(host, app) {
  const model = libraryModel(app);
  const input = host.querySelector('[data-search-input]');
  const win = app.doc.defaultView ?? globalThis;
  let timer = null;

  const stopTimer = () => { if (timer !== null) win.clearTimeout(timer); timer = null; };
  const submit = () => { stopTimer(); model.setQuery(input.value); };
  const onInput = () => { stopTimer(); timer = win.setTimeout(submit, PAUSE); };
  const onKey = event => {
    if (event.isComposing) return;
    if (event.key === 'Enter') { event.preventDefault(); submit(); }
    else if (event.key === 'Escape' && input.value) { event.preventDefault(); input.value = ''; submit(); }
  };
  // The bar shows the route's search (a chip removed, a calendar day, Back), except while the
  // user is typing what comes next.
  const sync = () => { if (timer === null && input.value !== model.query) input.value = model.query; };

  input.addEventListener('input', onInput);
  input.addEventListener('keydown', onKey);
  const stop = model.on(sync);
  sync();
  return {
    unmount() {
      stopTimer();
      stop();
      input.removeEventListener('input', onInput);
      input.removeEventListener('keydown', onKey);
    },
  };
}
