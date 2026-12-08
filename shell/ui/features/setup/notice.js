// The one-time notice of 1.0.0 (UI-12, C9). An existing user (onboarding complete) whose
// settings say `notice_1_0_0_shown: false` sees, once, what the changed consent text says:
// audio is kept 30 days by default, voices are labelled, and sending to the vault and JEV text
// checks are gone. It is a sheet, so it is read before the app is used. Closing it in any way
// (OK, Esc, its close button) records it as seen; a save the core refuses leaves it unrecorded,
// so the next start shows it again. It opens at most once in a window. A new user never sees
// it: finishing a setup that showed the consent step records it, since that text said the
// same. A user who resumed setup past consent sees it once setup finishes.
//
//   renderNotice(host, app)   watches the core's status for the notice falling due; returns
//                             `{ unmount() }`

export function renderNotice(host, app) {
  const t = app.i18n.forModule('setup');
  let stage = 'waiting';   // then 'open', then 'done'
  let sheet = null;

  const due = settings => settings?.onboarding_complete === true && settings.notice_1_0_0_shown === false && !app.state.coreStopped();

  function check() {
    if (stage !== 'waiting' || !due(app.state.settings())) return;
    stage = 'open';
    sheet = app.sheet({
      title: t('noticeTitle'),
      body: ({ h }) => [h('p', {}, t('noticeKept')), h('p', {}, t('noticeVoices')), h('p', {}, t('noticeGone'))],
      actions: [{ id: 'ok', label: t('noticeOk'), kind: 'primary' }],
      onClose: seen,
    });
    sheet.element.dataset.notice = '1.0.0';
    sheet.element.classList.add('setup-notice');
  }

  function seen() {
    if (stage !== 'open') return;
    stage = 'done';
    // A refusal shows as the shell's error toast (W33); the setting stays false for next time.
    app.call('settings.set', { values: { notice_1_0_0_shown: true } }).catch(() => {});
  }

  const off = app.state.on(check);
  check();
  return {
    unmount() {
      off();
      stage = 'done';
      sheet?.close('unmount');
    },
  };
}
