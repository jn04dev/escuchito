// People and their saved voices (SPK-8, SPK-16): each person the user has named, with the number
// of recordings they speak in and of their saved voices (`people.list`); Rename (`people.rename`;
// a name another person has is refused, and the sheet stays open with the core's reason beside
// the field, as well as the shell's toast) and
// Delete, after a confirm that says their voices go and their speakers are numbered again
// (`people.delete`; the window's speaker Undo ends with it, taken or refused, as the core's
// does). "Delete all saved voices" asks first too, and keeps the people
// (`people.delete_voiceprints` with `confirm: true`), and once the core takes it, the window's
// speaker Undo ends with the core's (speakers.js `undoEnded`). It counts every saved voice, those
// without a name too, which are nobody's in the list (`saved_voices` of `people.list`). The list
// is asked again when the library changes (an edit in the reader adds or renames a person). A
// voiceprint never reaches the page.
import { reasonOf, settingRow } from './form.js';
import { undoEnded } from '../speakers/speakers.js';

export function mountPeople(body, ctx) {
  const { app, t, h } = ctx;
  let alive = true;
  let people = [];
  let savedVoices = 0;

  const list = h('ul', { class: 'people' });
  const peopleRow = settingRow(ctx, { key: 'people', group: true, label: t('people'), help: t('peopleHelp'), control: list });
  const deleteAll = h('button', { type: 'button', class: 'button button-danger', dataset: { action: 'delete-voiceprints' } }, t('deleteVoiceprints'));
  const saved = h('p', { class: 'voiceprints-count' });
  const voicesRow = settingRow(ctx, { key: 'voiceprints', label: t('savedVoices'), help: t('deleteVoiceprintsHelp'), control: [saved, deleteAll] });

  const voiceCount = n => (n === 0 ? t('voicesNone') : n === 1 ? t('voicesOne') : t('voicesMany', { count: n }));
  const recordingCount = n => (n === 1 ? t('recordingsOne') : t('recordingsMany', { count: n }));

  // How well the voice is known (auto_match.maturity), which decides whether it can be named by
  // itself; the core says nothing while names are not suggested, or without a saved voice.
  function known(one) {
    const count = one.profile_recordings;
    const text = one.maturity === 'mature' ? t('voiceMature', { count }) : one.maturity === 'growing' ? t('voiceGrowing', { count })
      : one.maturity === 'new' ? t('voiceNew') : null;
    return text && h('p', { class: 'person-facts', dataset: { maturity: one.maturity } }, text);
  }

  function draw() {
    list.replaceChildren(...(people.length ? people.map(one => h('li', { class: 'person', dataset: { person: String(one.id) } },
      h('div', { class: 'person-text' }, h('p', { class: 'person-name' }, one.name),
        h('p', { class: 'person-facts' }, `${recordingCount(one.recordings)} · ${voiceCount(one.voiceprints)}`),
        known(one)),
      h('div', { class: 'person-actions' },
        h('button', { type: 'button', class: 'button', dataset: { action: 'person-rename' }, 'aria-label': t('renameNamed', { name: one.name }), on: { click: () => rename(one) } }, t('rename')),
        h('button', { type: 'button', class: 'button', dataset: { action: 'person-delete' }, 'aria-label': t('deleteNamed', { name: one.name }), on: { click: () => remove(one) } }, t('delete')))))
      : [h('li', { class: 'people-empty' }, t('peopleEmpty'))]));
    saved.replaceChildren(savedVoices ? (savedVoices === 1 ? t('savedVoicesOne') : t('savedVoicesMany', { count: savedVoices })) : t('savedVoicesNone'));
    deleteAll.disabled = savedVoices === 0;
  }

  async function load() {
    let answer;
    try {
      answer = await app.call('people.list');
    } catch {
      return;   // the shell shows the refusal or the stopped core
    }
    if (!alive) return;
    people = answer.people ?? [];
    savedVoices = answer.saved_voices ?? 0;
    draw();
  }

  function rename(one) {
    const field = h('input', { type: 'text', id: 'settings-person-name', autocomplete: 'off', spellcheck: 'false' });
    field.value = one.name;
    const error = h('p', { class: 'sheet-error', role: 'alert' });
    let busy = false;
    async function save() {
      if (busy) return;
      busy = true;
      try {
        await app.call('people.rename', { person_id: one.id, name: field.value });
        sheet.close('saved');
        load();
      } catch (failure) {
        if (failure.stopped) { sheet.close('stopped'); return; }
        error.replaceChildren(reasonOf(failure));
        field.focus();
      } finally {
        busy = false;
      }
    }
    field.addEventListener('keydown', event => { if (event.key === 'Enter') { event.preventDefault(); save(); } });
    const sheet = app.sheet({
      title: t('renameTitle', { name: one.name }),
      body: ({ h: make }) => [make('label', { class: 'setting-label', for: field.id }, t('name')), field, error],
      actions: [{ id: 'cancel', label: t('cancel') }, { id: 'save', label: t('save'), kind: 'primary' }],
      onAction: id => { if (id !== 'save') return true; save(); return false; },
    });
  }

  function remove(one) {
    app.sheet({
      title: t('deletePersonTitle', { name: one.name }),
      body: t('deletePersonBody'),
      actions: [{ id: 'cancel', label: t('cancel') }, { id: 'delete', label: t('delete'), kind: 'danger' }],
      onAction: async id => {
        if (id !== 'delete') return;
        let done = true;
        try { await app.call('people.delete', { person_id: one.id }); } catch { done = false; }   // the shell's toast says why
        undoEnded(app);   // the core ends every speaker Undo before it checks the person, taken or refused
        if (!done) return;
        app.toast(t('personDeleted', { name: one.name }));
        load();
      },
    });
  }

  deleteAll.addEventListener('click', () => {
    app.sheet({
      title: savedVoices === 1 ? t('deleteVoiceprintsTitleOne') : t('deleteVoiceprintsTitle', { count: savedVoices }),
      body: t('deleteVoiceprintsBody'),
      actions: [{ id: 'cancel', label: t('cancel') }, { id: 'delete', label: t('deleteVoiceprints'), kind: 'danger' }],
      onAction: async id => {
        if (id !== 'delete') return;
        try {
          const { voiceprints } = await app.call('people.delete_voiceprints', { confirm: true });
          undoEnded(app);   // the core has ended every speaker Undo; a refusal keeps it, so not in `catch`
          app.toast(voiceprints === 1 ? t('voiceprintsDeletedOne') : t('voiceprintsDeleted', { count: voiceprints }));
          load();
        } catch { /* the shell's toast says why */ }
      },
    });
  });

  body.append(peopleRow.row, voicesRow.row);
  draw();
  load();
  const off = app.on('library_changed', load);
  return { unmount() { alive = false; off(); } };
}
