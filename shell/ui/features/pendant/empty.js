// Empty pendant (UI-11; rulings D52 and D58; warning rows W29 and W30), as 0.2.10 ran it
// (app.js `emptyRowView`, `openEmpty`, `confirmEmpty`, `emptyModalView`): every recording on a
// pendant is deleted from it, for good, after a confirmation that names the pendant, the count
// read on its link, and what is lost. The core sends codes only (empty_service.py,
// empty_eligibility.py, empty_run.py); every line is worded here.
//
// The paired pendant's row reads `status.empty.paired` (its count, its link, the reason it is
// off, its run), and `device.empty.start` names the address, the link and the count the sheet
// showed, so the core refuses a run on anything else. A recognised pendant is first read on
// its own link (`device.empty.prepare`); the core then holds that link, the session's phase
// becomes `confirm`, and the sheet opens by itself; `device.empty.confirm` or `cancel` answers.
import { checkPendant } from './transfer.js';
import { when } from './words.js';

export const EMPTY_ACTIVE = new Set(['starting', 'connecting', 'confirm', 'running', 'stopping']);
const ENDED = new Set(['ended', 'refused', 'failed']);

// Each code the core sends, in words. A code with no words reads as the plain "not started".
const REASON = {
  supervisor_down: t => t('emptyReason_supervisor_down'), claiming: t => t('emptyReason_claiming'),
  run_active: t => t('emptyReason_run_active'), busy: t => t('emptyReason_busy'), not_connected: t => t('emptyReason_not_connected'),
  refused_firmware: t => t('emptyReason_refused_firmware'), refused_shape: t => t('emptyReason_refused_shape'),
  identity_unread: t => t('emptyReason_identity_unread'), firmware_unsupported: t => t('emptyReason_firmware_unsupported'),
  importing: t => t('emptyReason_importing'), preparing: t => t('emptyReason_preparing'), count_unknown: t => t('emptyReason_count_unknown'),
  count_zero: t => t('emptyReason_count_zero'), confirmation_invalid: t => t('emptyReason_confirmation_invalid'),
  confirmation_expired: t => t('emptyReason_confirmation_expired'), link_changed: t => t('emptyReason_link_changed'),
  device_changed: t => t('emptyReason_device_changed'), count_changed: t => t('emptyReason_count_changed'),
  paired_device: t => t('emptyReason_paired_device'), not_recognised: t => t('emptyReason_not_recognised'),
  connect_failed: t => t('emptyReason_connect_failed'), probe_failed: t => t('emptyReason_probe_failed'),
  link_lost: t => t('emptyReason_link_lost'), cancelled: t => t('emptyReason_cancelled'), not_started: t => t('emptyReason_not_started'),
  no_prepared_link: t => t('emptyReason_no_prepared_link'), runtime_unresponsive: t => t('emptyReason_runtime_unresponsive'),
  no_run: t => t('emptyReason_no_run'),
};
const STOP = {
  no_reply: t => t('emptyStop_no_reply'), not_ready_too_long: t => t('emptyStop_not_ready_too_long'),
  out_of_range_with_files: t => t('emptyStop_out_of_range_with_files'), unexpected_reply: (t, reply) => t('emptyStop_unexpected_reply', { reply }),
  count_not_falling: t => t('emptyStop_count_not_falling'), status_timeout: t => t('emptyStop_status_timeout'),
  status_read_failed: t => t('emptyStop_status_read_failed'), delete_refused: t => t('emptyStop_delete_refused'),
  write_failed: t => t('emptyStop_write_failed'),
};
const ADVICE = {
  restart: t => t('emptyAdvice_restart'), try_again: t => t('emptyAdvice_try_again'),
  report: t => t('emptyAdvice_report'), nothing_more: t => t('emptyAdvice_nothing_more'),
};

export const emptyReason = (t, code) => (REASON[code] ?? REASON.not_started)(t);

// The line of a run: its progress, contact lost when the core heard nothing for a minute
// (the run may still be deleting, so Cancel stays: ruling C13), or how it ended.
export function emptyRunText(t, run, name) {
  if (!run) return '';
  const deleted = run.deleted || 0;
  const counts = run.remaining == null ? t('emptyCountsUnread', { deleted }) : t('emptyCounts', { deleted, remaining: run.remaining });
  if (run.state === 'refused' || run.state === 'failed') return t('emptyRefused', { reason: emptyReason(t, run.reason) });
  if (run.stale && EMPTY_ACTIVE.has(run.state)) return t('emptyContactLost', { deleted });
  if (run.state === 'starting') return t('emptyStarting');
  if (run.state === 'connecting') return t('emptyConnecting');
  if (run.state === 'confirm') return t('emptyConfirmPending');
  if (run.state === 'running') return run.remaining == null ? t('emptyRunningUnread') : t('emptyRunning', { deleted, remaining: run.remaining });
  if (run.state === 'stopping') return t('emptyStopping', { deleted });
  if (run.state !== 'ended') return '';
  let line;
  if (run.outcome === 'emptied') line = !deleted ? t('emptyAlreadyEmpty', { name }) : deleted === 1 ? t('emptyEmptiedOne', { name }) : t('emptyEmptied', { name, deleted });
  else if (run.outcome === 'cancelled') line = t('emptyCancelled', { counts });
  else if (run.outcome === 'link_lost') line = t('emptyLinkLost', { name, counts });
  else line = t('emptyStopped', { reason: (STOP[run.reason] ?? STOP.write_failed)(t, run.reply ?? ''), counts, advice: run.advice ? (ADVICE[run.advice] ?? ADVICE.try_again)(t) : '' });
  return run.delete_unanswered ? `${line} ${t('emptyUnanswered')}` : line;
}

// A recognised pendant's run is the core's one Empty session, when it is that pendant's.
export function recognisedRun(empty, address) {
  const session = empty?.session ?? {};
  if (session.address !== address || !session.phase || session.phase === 'idle') return null;
  return { ...session, state: ['connecting', 'confirm', 'failed'].includes(session.phase) ? session.phase : session.state || session.phase };
}

// One pendant's row: its button (or Cancel while a run deletes), the run's line, the reason it
// is off, and Close once a run ended.
export function emptyRow(pendant, { route, address, name, reason, run }) {
  const { app: { h }, t } = pendant;
  const active = !!run && EMPTY_ACTIVE.has(run.state);
  const line = emptyRunText(t, run, name);
  const off = !!reason || pendant.stopped();
  const action = active
    ? (['running', 'stopping'].includes(run.state)
      ? h('button', { type: 'button', class: 'button', disabled: run.state === 'stopping', dataset: { action: 'empty-cancel-run', address, focus: `empty-cancel-${route}` },
        on: { click: () => pendant.app.call('device.empty.cancel', { address }).catch(() => {}) } }, t('cancel'))
      : null)
    : h('button', { type: 'button', class: 'button', disabled: off, dataset: { action: 'empty-open', route, address, focus: `empty-open-${route}` },
      on: { click: () => openEmpty(pendant, route, address) } }, t('emptyPendant'));
  const done = !active && run && ENDED.has(run.state)
    ? h('button', { type: 'button', class: 'pendant-link', dataset: { action: 'empty-dismiss', focus: `empty-dismiss-${route}` },
      on: { click: () => pendant.app.call('device.empty.dismiss', {}).catch(() => {}) } }, t('close')) : null;
  return h('div', { class: 'pendant-empty', dataset: { emptyRow: route, address } },
    h('div', { class: 'pendant-actions' }, action, done),
    line ? h('p', { class: 'pendant-activity', role: 'status' }, line) : null,
    !active && reason ? h('p', { class: 'pendant-hint' }, emptyReason(t, reason)) : null);
}

// Begin: the paired pendant asks at once; a recognised one is read on its own link first.
export async function openEmpty(pendant, route, address) {
  const empty = pendant.status()?.empty;
  if (route === 'paired') {
    const row = empty?.paired;
    if (!row || row.reason || row.address !== address) return;
    confirmSheet(pendant, { route, address: row.address, name: row.name || pendant.t('omi'), shortId: row.short_id, count: row.count,
      readAt: row.count_read_at, link: row.link, lastImportAt: row.last_import_at });
    return;
  }
  pendant.guess({ emptySession: { phase: 'connecting', address } });
  try {
    const answer = await pendant.app.call('device.empty.prepare', { address });
    if (!answer?.started) pendant.guess({ emptySession: { phase: 'failed', address, reason: answer?.reason } });
  } catch {
    pendant.set({ emptySession: null });
  }
}

// The confirmation. Cancel comes first and has focus, so a stray Return cancels.
function confirmSheet(pendant, m) {
  const { app, t } = pendant;
  const paired = m.route === 'paired';
  let answered = false;
  let holder = null;

  const sheet = app.sheet({
    title: t('emptyConfirmTitle', { name: m.name }),
    body: ({ h }) => (holder = h('div', { class: 'pendant-confirm' })),
    actions: [{ id: 'cancel', label: t('cancel') },
      ...(paired ? [{ id: 'empty-import-first', label: t('emptyImportFirst') }] : []),
      { id: 'empty-confirm', label: deleteLabel(), kind: 'danger' }],
    onAction: id => {
      if (id === 'empty-confirm') { confirm(); return false; }
      if (m.busy) return false;
      answered = true;
      if (id === 'empty-import-first') checkPendant(pendant);
      else letGo();
      return true;
    },
    onClose: () => { if (!answered) letGo(); pendant.local.emptySheet = null; },
  });
  pendant.local.emptySheet = { link: m.link, close: () => { answered = true; sheet.close('replaced'); } };

  function deleteLabel() { return m.count === 1 ? t('emptyDeleteOne') : t('emptyDeleteMany', { count: m.count }); }

  function render() {
    const { h } = app;
    const lost = paired ? (m.lastImportAt ? t('emptyConfirmPairedImport', { when: when(t, pendant.locale(), m.lastImportAt) }) : t('emptyConfirmPairedNoImport')) : '';
    const note = m.changed ? t('emptyCountChanged', { count: m.count }) : m.refused ? t('emptyRefused', { reason: emptyReason(t, m.refused) }) : '';
    holder.replaceChildren(...[
      h('p', {}, m.count === 1 ? t('emptyConfirmCountOne', { name: m.name, id: m.shortId, when: when(t, pendant.locale(), m.readAt) })
        : t('emptyConfirmCount', { name: m.name, id: m.shortId, count: m.count, when: when(t, pendant.locale(), m.readAt) })),
      lost ? h('p', { class: 'pendant-warning' }, lost) : null,
      h('p', {}, t('emptyConfirmUndo')),
      note ? h('p', { class: 'pendant-warning', role: 'status' }, note) : null].filter(Boolean));
    const button = sheet.element.querySelector('[data-action="empty-confirm"]');
    button.textContent = deleteLabel();
    for (const one of sheet.element.querySelectorAll('.sheet-actions button')) one.disabled = !!m.busy;
  }

  // A recognised pendant's held link is let go, with nothing deleted.
  function letGo() {
    if (!paired) pendant.app.call('device.empty.cancel', { address: m.address }).catch(() => {});
  }

  async function confirm() {
    if (m.busy) return;
    const row = pendant.status()?.empty?.paired;
    if (paired && (!row || row.count !== m.count || row.link !== m.link)) {
      // What the sheet says is no longer true: show the new count and ask again.
      if (row) Object.assign(m, { count: row.count, link: row.link, readAt: row.count_read_at, changed: true, refused: null });
      render();
      return;
    }
    m.busy = true;
    render();
    try {
      const answer = await app.call(paired ? 'device.empty.start' : 'device.empty.confirm',
        paired ? { address: m.address, link: m.link, count: m.count } : { address: m.address, link: m.link });
      if (answer?.started) { answered = true; sheet.close('started'); return; }
      Object.assign(m, { refused: answer?.reason || 'not_started', changed: false });
    } catch {
      m.refused = 'not_started';
    }
    m.busy = false;
    if (sheet.isOpen()) render();
  }

  render();
  return sheet;
}

// A recognised pendant's sheet opens once its count is read on the held link (phase confirm).
export function watchEmpty(pendant) {
  let prompted = null;
  pendant.app.state.on(() => {
    const session = pendant.status()?.empty?.session;
    if (session?.phase !== 'confirm' || !session.link || session.link === prompted || pendant.local.emptySheet) return;
    prompted = session.link;
    confirmSheet(pendant, { route: 'recognised', address: session.address, name: session.name || pendant.t('omi'), shortId: session.short_id,
      count: session.count, readAt: session.read_at, link: session.link });
  });
}
