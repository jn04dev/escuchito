// Voices to name on the home screen (SPK-11, SPK-12): the voices the core queues (unnamed,
// undismissed, merged into none, with at least 30 seconds of talk, outside Deleted), newest
// recording first, a page at a time. Each card has the voice's clip, its number, its
// recording's date and its talk, a name field with the known names offered, any "Sounds like"
// offer, Open recording, and a small Dismiss (C8: the approved design does not show it). An
// edit made here says what it did, with Undo while it is still the window's last edit. With
// no voice waiting it draws nothing, so the home screen hides its place.
import { openRecording } from '../reader/reader.js';
import { clipButton, settleClips } from './clip.js';
import { nameField } from './name-field.js';
import { offerLine } from './offer.js';
import { lastUndo, speakerEdit, undoLast, watchEdits } from './session.js';
import { svgIcon } from '../../ui/dom.js';
import { firstControl, keepFocus, lost } from './focus.js';
import { recordedWhen, speakerName, talkTime, undoWords } from './words.js';

export const PAGE = 12;
// The most voices one read may ask for (core speakers/service.py MAX_PAGE): Show more stops there.
export const MOST = 500;

export function mountVoices(host, app) {
  const t = app.i18n.forModule('speakers');
  const { h } = app;
  let queue = { voices: [], total: 0, next_offset: null };
  let wanted = PAGE;
  let asked = 0;
  let gone = false;
  let done = null;   // { words, undo }: the last edit made here
  const fields = new Map();   // the name field of each card, kept across redraws

  // Only the newest read is drawn. Every page shown so far is read again, from the start.
  async function read() {
    const mine = ++asked;
    let answer;
    try { answer = await app.rpc.call('speakers.queue', { limit: wanted, offset: 0 }); } catch { return; }
    if (gone || mine !== asked) return;
    queue = answer;
    draw();
  }

  // An edit takes its card away (named, dismissed) or its offer: the keyboard then lands on
  // the Undo of what was just done rather than on the page.
  let placing = 0;   // edits and Show more in flight: each places the keyboard itself once it lands
  async function edit(voice, method, params, words) {
    placing += 1;
    let answer;
    try {
      answer = await speakerEdit(app, method, params);
      if (answer) done = { words, undo: lastUndo(app) };
      await read();
    } finally { placing -= 1; }
    if (lost(app.doc)) landing()?.focus();
    return answer !== null;
  }

  function fieldOf(voice, who) {
    if (!fields.has(voice.speaker_id)) {
      const field = nameField(app, {
        label: t('nameForVoice', { speaker: who, when: recordedWhen(voice.recorded_at, app.i18n.locale(), t) }),
        async onSave(choice, name) {
          field.busy(true);
          const named = await edit(voice, 'speakers.name', { speaker_id: voice.speaker_id, ...choice }, t('voiceNamed', { speaker: who, name }));
          field.busy(false);
          if (named) { field.clear(); fields.delete(voice.speaker_id); }
        },
      });
      fields.set(voice.speaker_id, field);
    }
    return fields.get(voice.speaker_id);
  }

  function voiceCard(voice) {
    const speaker = { id: voice.speaker_id, clip: voice.clip_path, label: voice.label, name: null };
    const who = speakerName(speaker, t);
    const offer = voice.suggestion;
    const answer = value => edit(voice, 'speakers.suggestion', { speaker_id: voice.speaker_id, person_id: offer.person_id, answer: value },
      value === 'yes' ? t('voiceNamed', { speaker: who, name: offer.name }) : t('voiceNotThem', { speaker: who, name: offer.name }));
    return h('li', { class: 'voice-card', dataset: { speakerId: voice.speaker_id } },
      h('div', { class: 'voice-head' },
        clipButton(app, speaker),
        h('div', { class: 'voice-what' },
          h('span', { class: 'voice-speaker' }, who),
          h('span', { class: 'voice-when' }, recordedWhen(voice.recorded_at, app.i18n.locale(), t)),
          h('span', { class: 'voice-talk' }, t('talkOf', { time: talkTime(voice.talk_s, t) })))),
      fieldOf(voice, who).element,
      offer ? offerLine(app, offer, answer) : null,
      h('div', { class: 'voice-foot' },
        h('button', { type: 'button', class: 'link-button voice-open', dataset: { focusKey: `open:${voice.speaker_id}` }, on: { click: () => openRecording(app, voice.session_id) } }, t('openRecording')),
        h('button', {
          type: 'button', class: 'link-button voice-dismiss', dataset: { focusKey: `dismiss:${voice.speaker_id}` },
          on: { click: () => edit(voice, 'speakers.dismiss', { speaker_id: voice.speaker_id }, t('voiceDismissed', { speaker: who })) },
        }, t('dismiss'))));
  }

  // After Show more the keyboard goes to the first card it brought, if it is still on Show more
  // (or lost).
  async function showMore() {
    const from = queue.voices.length;
    wanted = Math.min(wanted + PAGE, MOST);
    placing += 1;
    try { await read(); } finally { placing -= 1; }
    if (!lost(app.doc) && app.doc.activeElement.dataset?.focusKey !== 'more') return;
    (firstControl(host.querySelectorAll('.voice-card')[from]) ?? (lost(app.doc) ? landing() : null))?.focus();
  }

  // A redraw keeps the keyboard's place (focus.js). When its control is gone it lands on the
  // Undo of what was just done, else on the first card, else on Show more; while an edit or
  // Show more is in flight, it places the keyboard itself once it lands.
  const landing = () => (placing ? null
    : host.querySelector('.voices-done .speaker-undo') ?? firstControl(host.querySelector('.voice-card')) ?? host.querySelector('.voices-more'));
  const draw = () => keepFocus(app.doc, host, paint, landing);

  function paint() {
    const live = done && done.undo && lastUndo(app) === done.undo ? done : null;
    for (const id of fields.keys()) if (!queue.voices.some(voice => voice.speaker_id === id)) fields.delete(id);
    if (!queue.total && !live) { host.replaceChildren(); settleClips(app); return; }
    const typing = [...fields.values()].find(field => field.element.contains(app.doc.activeElement));
    host.replaceChildren(...[
      h('h2', { class: 'speakers-heading' }, h('span', {}, t('voicesTitle')), ' ',
        h('span', { class: 'speakers-count' }, t('voicesWaiting', { count: queue.total }))),
      live ? h('p', { class: 'voices-done', role: 'status' }, h('span', { class: 'voices-done-text' }, live.words), ' ',
        h('button', { type: 'button', class: 'button speaker-undo', on: { click: async () => { await undoLast(app, live.undo.session_id); await read(); } } },
          svgIcon(app.doc, 'undo'), h('span', {}, undoWords(live.undo.kind, t)))) : null,
      queue.voices.length ? h('ul', { class: 'voice-cards' }, queue.voices.map(voiceCard)) : null,
      queue.next_offset != null && wanted < MOST ? h('button', { type: 'button', class: 'button voices-more', dataset: { focusKey: 'more' }, on: { click: showMore } }, t('showMore')) : null,
    ].filter(Boolean));
    typing?.focus();
    settleClips(app);
  }

  read();
  let suggesting = app.state.settings()?.suggest_names;
  const onState = () => {
    const now = app.state.settings()?.suggest_names;
    if (now !== suggesting) { suggesting = now; read(); }
  };
  const stops = [app.on('library_changed', () => read()), watchEdits(app, () => draw()), app.i18n.onChange(() => { fields.clear(); draw(); }), app.state.on(onState)];
  return { unmount() { gone = true; for (const stop of stops) stop(); host.replaceChildren(); settleClips(app); } };
}
