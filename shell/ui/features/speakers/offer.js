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
