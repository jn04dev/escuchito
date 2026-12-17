// "Sounds like <name>" with Yes and Not them (SPK-10), for a voice the core offers a person for
// while "Suggest names" is on. The offer never names anyone by itself: `answer('yes')` or
// `answer('not_them')` is the caller's edit (speakers.suggestion), which Undo can revert.
export function offerLine(app, offer, answer) {
  const t = app.i18n.forModule('speakers');
  const { h } = app;
  return h('div', { class: 'speaker-offer' },
    h('span', { class: 'speaker-offer-text' }, t('soundsLike', { name: offer.name })),
    h('span', { class: 'speaker-offer-actions' },
      h('button', { type: 'button', class: 'button', dataset: { answer: 'yes' }, on: { click: () => answer('yes') } }, t('yes')),
      h('button', { type: 'button', class: 'button', dataset: { answer: 'not_them' }, on: { click: () => answer('not_them') } }, t('notThem'))));
}

// "Auto-matched · Undo" (v1.3) under a speaker the core named by itself on a sure voice match
// (the opt-in setting `auto_approve_speakers`; core speakers/auto_match.py). Undo removes the
// name and remembers "not them", so it is never matched again; Keep confirms it, and only then
// does the voice add to the person's saved voice. Each is an edit (speakers.auto) that the
// recording's Undo can revert.
export function autoLine(app, answer) {
  const t = app.i18n.forModule('speakers');
  const { h } = app;
  return h('div', { class: 'speaker-auto' },
    h('span', { class: 'speaker-auto-text', title: t('autoMatchedHint') }, t('autoMatched')),
    h('span', { class: 'speaker-auto-actions' },
      h('button', { type: 'button', class: 'button', dataset: { answer: 'undo' }, on: { click: () => answer('undo') } }, t('autoUndo')),
      h('button', { type: 'button', class: 'button', dataset: { answer: 'keep' }, on: { click: () => answer('keep') } }, t('autoKeep'))));
}
