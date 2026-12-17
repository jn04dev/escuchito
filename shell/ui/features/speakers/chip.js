// One speaker's chip in the reader's row (UI-6): its clip button, its name or number (a button
// that opens the name field, SPK-6), its talk time, and its actions menu: name or change the
// name, remove it, and "same person as" each other speaker (a merge into that one, SPK-7). All
// of a speaker's actions sit in that one menu. `row` is the row's context (row.js): `view` the
// recording, `naming` the open name fields by speaker id (kept across redraws, so a refresh
// does not lose what is typed), `edit` one speaker edit, and `focusChip` after a redraw.
import { clipButton } from './clip.js';
import { nameField } from './name-field.js';
import { autoLine, offerLine } from './offer.js';
import { speakerName, talkTime } from './words.js';

export function speakerChip(app, row, speaker) {
  const t = app.i18n.forModule('speakers');
  const { h } = app;
  const who = speakerName(speaker, t);
  const editable = !row.view.deleted;

  const name = h('button', {
    type: 'button', class: 'speaker-name', disabled: !editable, dataset: { focusKey: `name:${speaker.id}` },
    title: editable ? (speaker.name ? t('changeName') : t('nameSpeaker')) : null,
    on: { click: () => startNaming(app, row, speaker) },
  }, who);
  const actions = editable ? h('button', {
    type: 'button', class: 'icon-button speaker-actions', 'aria-haspopup': 'menu', 'aria-expanded': 'false', dataset: { focusKey: `actions:${speaker.id}` },
    'aria-label': t('actionsFor', { speaker: who }), title: t('actionsFor', { speaker: who }),
    on: { click: () => openActions(app, row, speaker, actions) },
  }, app.icon('more')) : null;
  const field = row.naming.get(speaker.id);
  const offer = editable && !field ? row.offers.get(speaker.id) : null;
  const auto = editable && !field && speaker.auto === true && speaker.name;

  return h('li', { class: 'speaker-chip', dataset: { speakerId: speaker.id, label: speaker.label } },
    h('div', { class: 'speaker-chip-main' },
      clipButton(app, speaker),
      field ? field.element : name,
      field ? null : h('span', { class: 'speaker-talk' }, talkTime(speaker.talk_s, t)),
      field ? null : actions),
    offer ? offerLine(app, offer, value => row.edit('speakers.suggestion', { speaker_id: speaker.id, person_id: offer.person_id, answer: value })) : null,
    auto ? autoLine(app, value => row.edit('speakers.auto', { speaker_id: speaker.id, answer: value })) : null);
}

function openActions(app, row, speaker, anchor) {
  const t = app.i18n.forModule('speakers');
  const others = row.view.speakers.filter(other => other.id !== speaker.id);
  const items = [
    { id: 'name', label: speaker.name ? t('changeName') : t('nameSpeaker') },
    speaker.name ? { id: 'unname', label: t('removeName') } : null,
    ...others.map(other => ({ id: `merge:${other.id}`, label: t('sameAs', { speaker: speakerName(other, t) }) })),
  ].filter(Boolean);
  app.menu({
    anchor, label: t('actionsFor', { speaker: speakerName(speaker, t) }), items,
    onSelect(id) {
      if (id === 'name') startNaming(app, row, speaker);
      else if (id === 'unname') row.edit('speakers.unname', { speaker_id: speaker.id });
      else if (id.startsWith('merge:')) row.edit('speakers.merge', { speaker_id: speaker.id, into_speaker_id: Number(id.slice(6)) });
    },
  });
}

function startNaming(app, row, speaker) {
  const t = app.i18n.forModule('speakers');
  if (row.naming.has(speaker.id)) { row.naming.get(speaker.id).focus(); return; }
  const stop = () => { row.naming.delete(speaker.id); row.redraw(); row.focusChip(speaker.id); };
  const field = nameField(app, {
    label: t('nameFor', { speaker: speakerName(speaker, t) }),
    initial: speaker.name ?? '',
    onCancel: stop,
    async onSave(choice) {
      field.busy(true);
      const done = await row.edit('speakers.name', { speaker_id: speaker.id, ...choice });
      field.busy(false);
      if (done) stop();
    },
  });
  row.naming.set(speaker.id, field);
  row.redraw();
  field.focus();
}
