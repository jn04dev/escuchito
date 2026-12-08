// A name field that offers the known names as the user types (SPK-6): a combobox over the
// people the core lists (`people.list`), read each time the field takes focus, so a person
// named or deleted since (from another card, say) is followed. A name is offered when a
// word of it starts with the text typed, accents and case aside; the name starting with the
// text first, then by name. Up and Down move through the offers, Enter saves (the offer
// chosen, else the text typed), Esc cancels (a field with no `onCancel`, always shown, has no
// Cancel button, and Esc clears it). The field takes those keys itself, so the shell routes
// none of them (core/keys.js leaves a key a control took).
//
//   const field = nameField(app, { label, initial, onSave, onCancel, suggest });
//   onSave({ person_id }, name) for an offer chosen, onSave({ name }, name) for text typed,
//   `name` the words to show; it may answer a promise, and the field waits on it.
//   `field.element`, `field.focus()`, `field.busy(on)`, `field.clear()`, and
//   `field.error(words)` shows what is wrong (as an empty name does). With `suggest: false`
//   (renaming a person) no known names are offered.
const LIMIT = 6;
let serial = 0;

const plain = text => String(text).normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();
const tidy = text => String(text).split(/\s+/).filter(Boolean).join(' ');

// The known names a typed text calls for, best first.
export function offers(people, typed) {
  const want = plain(tidy(typed));
  if (!want) return [];
  const starts = person => plain(person.name).startsWith(want);
  return people
    .filter(person => {
      const words = plain(person.name).split(/\s+/);
      return words.some((_, at) => words.slice(at).join(' ').startsWith(want));
    })
    .sort((a, b) => Number(starts(b)) - Number(starts(a)) || a.name.localeCompare(b.name))
    .slice(0, LIMIT);
}

export function nameField(app, { label, initial = '', onSave, onCancel, suggest = true }) {
  const t = app.i18n.forModule('speakers');
  const { h } = app;
  const id = `name-field-${++serial}`;
  let people = [];
  let shown = [];
  let active = -1;
  let busy = false;

  const input = h('input', {
    type: 'text', autocomplete: 'off', spellcheck: 'false', role: 'combobox', 'aria-autocomplete': 'list',
    'aria-expanded': 'false', 'aria-controls': `${id}-list`, 'aria-label': label, placeholder: t('namePlaceholder'),
    on: { input: () => { clearError(); show(); }, keydown: onKey, focus: () => { if (suggest) readPeople(); } },
  });
  input.value = initial;
  const list = h('ul', { id: `${id}-list`, class: 'name-options', role: 'listbox', 'aria-label': t('knownNames'), hidden: true });
  const error = h('p', { class: 'field-error', id: `${id}-error`, hidden: true });
  const save = h('button', { type: 'button', class: 'button button-primary', dataset: { action: 'save' }, on: { click: () => submit() } }, t('save'));
  const cancel = onCancel ? h('button', { type: 'button', class: 'button', dataset: { action: 'cancel' }, on: { click: () => onCancel() } }, t('cancel')) : null;
  const element = h('div', { class: 'name-field', role: 'group', 'aria-label': label }, input, list, h('div', { class: 'name-field-actions' }, save, cancel), error);

  // Typing clears the offer chosen; a fresh read of the known names (`keep`) keeps it by person,
  // so a redraw's refocus never turns Enter into saving the typed letters.
  function show(keep = false) {
    const chosen = keep ? shown[active]?.id : undefined;
    shown = offers(people, input.value);
    active = chosen === undefined ? -1 : shown.findIndex(person => person.id === chosen);
    list.replaceChildren(...shown.map((person, at) => h('li', {
      id: `${id}-option-${at}`, role: 'option', class: 'name-option', 'aria-selected': 'false',
      // Taking the press before the field loses focus keeps the field open for the choice.
      on: { mousedown: event => event.preventDefault(), click: () => submit(person) },
    }, person.name)));
    list.hidden = !shown.length;
    input.setAttribute('aria-expanded', String(shown.length > 0));
    mark();
  }
  // The last answer stays until a newer one lands; only the newest read is kept.
  let reads = 0;
  function readPeople() {
    const mine = ++reads;
    app.rpc.call('people.list').then(answer => {
      if (mine !== reads) return;
      people = answer?.people ?? [];
      if (input.value) show(true);
    }, () => {});
  }
  function mark() {
    [...list.children].forEach((option, at) => option.setAttribute('aria-selected', String(at === active)));
    if (active >= 0) input.setAttribute('aria-activedescendant', `${id}-option-${active}`);
    else input.removeAttribute('aria-activedescendant');
  }
  function clear() {
    input.value = '';
    clearError();
    show();
  }
  function showError(words) {
    error.textContent = words;
    error.hidden = false;
    input.setAttribute('aria-invalid', 'true');
    input.setAttribute('aria-describedby', error.id);
    input.focus();
  }
  function clearError() {
    error.hidden = true;
    input.removeAttribute('aria-invalid');
    input.removeAttribute('aria-describedby');
  }
  function onKey(event) {
    const moves = { ArrowDown: 1, ArrowUp: -1 };
    if (event.key in moves) {
      event.preventDefault();
      // The offers and "none chosen" (-1) in a ring.
      const ring = shown.length + 1;
      active = ((active + 1 + moves[event.key]) % ring + ring) % ring - 1;
      mark();
    } else if (event.key === 'Enter') {
      event.preventDefault();
      submit(active >= 0 ? shown[active] : null);
    } else if (event.key === 'Escape') {
      event.preventDefault();
      if (onCancel) onCancel();
      else clear();
    }
  }
  async function submit(person = null) {
    if (busy) return;
    const typed = tidy(input.value);
    if (!person && !typed) { showError(t('nameEmpty')); return; }
    await onSave(person ? { person_id: person.id } : { name: typed }, person ? person.name : typed);
  }

  return {
    element,
    focus: () => input.focus(),
    clear,
    error: showError,
    busy(on) { busy = on; save.disabled = on; input.toggleAttribute('aria-busy', on); },
  };
}
