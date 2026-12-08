// People on the home screen (SPK-8): each person the user has named, by name (as the core
// lists them), with the recordings they speak in and their saved voices, and Rename and
// Delete in a small menu. A rename to a name another person has is refused in the field, in
// the window's language, before the core is asked (names are one person whatever their
// letters' case, spec section 2). Delete asks first; the core then deletes their saved voices
// and numbers their speakers again, and ends every speaker Undo, so this window's ends too.
// The first twelve show, with Show all for the rest; with nobody named it draws nothing.
import { nameField } from './name-field.js';
import { undoEnded, watchEdits } from './session.js';
import { firstControl, keepFocus } from './focus.js';

export const SHOWN = 12;
const key = name => String(name).split(/\s+/).filter(Boolean).join(' ').normalize('NFC').toLowerCase();

export function mountPeople(host, app) {
  const t = app.i18n.forModule('speakers');
  const { h } = app;
  let people = [];
  let asked = 0;
  let gone = false;
  let all = false;
  let renaming = null;   // { id, field }

  async function read() {
    const mine = ++asked;
    let answer;
    try { answer = await app.rpc.call('people.list'); } catch { return; }
    if (gone || mine !== asked) return;
    people = answer?.people ?? [];
    draw();
  }

  const counted = person => (person.recordings === 0 ? t('inNoRecording')
    : person.recordings === 1 ? t('inOneRecording') : t('inRecordings', { count: person.recordings }));
  const voices = person => (!person.voiceprints ? ''
    : person.voiceprints === 1 ? t('oneSavedVoice') : t('savedVoices', { count: person.voiceprints }));

  function startRename(person) {
    const stop = () => {
      renaming = null;
      draw();
      host.querySelector(`.person[data-person-id="${person.id}"] .person-actions`)?.focus();
    };
    const field = nameField(app, {
      label: t('renamePerson', { name: person.name }), initial: person.name, suggest: false, onCancel: stop,
      async onSave(choice) {
        if (people.some(other => other.id !== person.id && key(other.name) === key(choice.name))) { field.error(t('nameTaken')); return; }
        field.busy(true);
        let done = true;
        try { await app.call('people.rename', { person_id: person.id, name: choice.name }); } catch { done = false; }
        field.busy(false);
        if (done) { stop(); read(); }
      },
    });
    renaming = { id: person.id, field };
    draw();
    field.focus();
  }

  function askDelete(person) {
    const gone = !person.voiceprints ? null : person.voiceprints === 1 ? t('deleteOneVoice') : t('deleteVoices', { count: person.voiceprints });
    const body = [t('deleteBody', { name: person.name }), gone, t('deleteFinal')].filter(Boolean).join(' ');
    app.sheet({
      title: t('deleteTitle', { name: person.name }), body,
      actions: [{ id: 'cancel', label: t('cancel') }, { id: 'delete', label: t('deletePerson'), kind: 'danger' }],
      onAction: id => { if (id === 'delete') remove(person); },
    });
  }

  // The core ends every speaker Undo before it checks the person (core
  // speakers/people_service.py), so the window's ends whether the delete is taken or refused.
  async function remove(person) {
    let done = true;
    try { await app.call('people.delete', { person_id: person.id }); } catch { done = false; }
    undoEnded(app);
    if (done) app.toast(t('personDeleted', { name: person.name }));
    read();
  }

  function personItem(person) {
    if (renaming?.id === person.id) return h('li', { class: 'person person-renaming', dataset: { personId: person.id } }, renaming.field.element);
    const actions = h('button', {
      type: 'button', class: 'icon-button person-actions', 'aria-haspopup': 'menu', 'aria-expanded': 'false', dataset: { focusKey: `person:${person.id}` },
      'aria-label': t('personActions', { name: person.name }), title: t('personActions', { name: person.name }),
      on: {
        click: () => app.menu({
          anchor: actions, label: t('personActions', { name: person.name }),
          items: [{ id: 'rename', label: t('renameMenu') }, { id: 'delete', label: t('deleteMenu') }],
          onSelect: id => (id === 'rename' ? startRename(person) : askDelete(person)),
        }),
      },
    }, app.icon('more'));
    return h('li', { class: 'person', dataset: { personId: person.id } },
      h('div', { class: 'person-text' },
        h('span', { class: 'person-name' }, person.name),
        h('span', { class: 'person-count' }, counted(person)),
        h('span', { class: 'person-voices' }, voices(person))),
      actions);
  }

  // A redraw keeps the keyboard's place (focus.js); when its control is gone it lands on Show
  // all (or Show fewer), else on the first person.
  const draw = () => keepFocus(app.doc, host, paint, () => host.querySelector('.people-all') ?? firstControl(host.querySelector('.person')));

  function paint() {
    if (renaming && !people.some(person => person.id === renaming.id)) renaming = null;
    if (!people.length) { host.replaceChildren(); return; }
    const typing = renaming?.field.element.contains(app.doc.activeElement);
    const shown = all ? people : people.slice(0, SHOWN);
    host.replaceChildren(...[
      h('h2', { class: 'speakers-heading' }, t('peopleTitle')),
      h('ul', { class: 'people' }, shown.map(personItem)),
      people.length > SHOWN ? h('button', { type: 'button', class: 'link-button people-all', dataset: { focusKey: 'all' }, 'aria-expanded': String(all), on: { click: () => { all = !all; draw(); } } },
        all ? t('showFewer') : t('showAll', { count: people.length })) : null,
    ].filter(Boolean));
    if (typing) renaming.field.focus();
  }

  read();
  const stops = [app.on('library_changed', () => read()), watchEdits(app, () => read()), app.i18n.onChange(() => { renaming = null; draw(); })];
  return { unmount() { gone = true; for (const stop of stops) stop(); host.replaceChildren(); } };
}
