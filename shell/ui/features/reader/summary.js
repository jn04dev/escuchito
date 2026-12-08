// The summary and its states (SUM-2, SUM-4, SUM-5, UI-17): `library.recording`'s `summary`
// (`text`, `status`, `error`) under the title, in a section the user can close (the reader
// keeps that choice while the app runs). No topics and no suggested participants (SUM-4).
//
// | status (summary_analysis.Status) | what shows                                     | retry |
// |----------------------------------|------------------------------------------------|-------|
// | ready                            | the text                                       |       |
// | filtered                         | the text, and SUM-5's flag naming the filter   | yes   |
// | incomplete                       | the text and SUM-5's flag; with no text,       | yes   |
// |                                  | "No summary yet: Apple's model did not answer" |       |
// | refused                          | "No summary: Apple's model filtered this ..."  | yes   |
// | unavailable                      | why there is none and where to turn it on      | yes   |
// | pending, analyzing               | that it is being made                          |       |
// | error                            | that it could not be made                      | yes   |
// | no_conversation                  | that there was nothing to summarise            |       |
// | none                             | no section                                     |       |
//
// An unavailable model (SUM-2): the helper's reason (summary_helper.Unavailable: macOS's
// deviceNotEligible, appleIntelligenceNotEnabled, modelNotReady, assetsUnavailable or the
// unknown `other`, or the core's own helperMissing) picks the words (L08 deferred rows 5 and
// 12). The read model gives that code as `summary.reason` (library/query.py
// `_unavailable_reason`, the record's `analysis_unavailable_reason`), or null when the record
// holds none; then only helperMissing is told apart, by the one message the core writes for it
// (summary_helper.py `call`: "the summary helper cannot start: ..."), and every other reason
// has the general words.

const HELPER_MISSING = /^the summary helper cannot start\b/;
const RETRY = new Set(['filtered', 'incomplete', 'refused', 'unavailable', 'error']);

function unavailableNote(summary, t) {
  const reason = summary.reason || (HELPER_MISSING.test(summary.error ?? '') ? 'helperMissing' : '');
  switch (reason) {
    case 'appleIntelligenceNotEnabled': return t('summaryOff');
    case 'deviceNotEligible': return t('summaryNotEligible');
    case 'modelNotReady': return t('summaryNotReady');
    case 'assetsUnavailable': return t('summaryNoAssets');
    case 'other': return t('summaryOther');
    case 'helperMissing': return t('summaryHelperMissing');
    default: return t('summaryUnavailable');
  }
}

function noteOf(summary, t) {
  const text = summary.text;
  switch (summary.status) {
    case 'filtered': return t('summaryFiltered');
    case 'incomplete': return text ? t('summaryIncomplete') : t('summaryNoAnswer');
    case 'refused': return t('summaryRefused');
    case 'unavailable': return unavailableNote(summary, t);
    case 'pending': case 'analyzing': return t('summaryMaking');
    case 'error': return t('summaryError');
    case 'no_conversation': return t('summaryNothing');
    default: return null;
  }
}

// What the section holds, or null for none. Text shows in every state but refused (whose
// text, if any, is not the model's summary of this recording).
export function summaryState(summary, t) {
  if (!summary || (!summary.status && !summary.text)) return null;
  return {
    text: summary.text && summary.status !== 'refused' ? summary.text : null,
    note: noteOf(summary, t),
    tone: ['filtered', 'incomplete', 'refused', 'unavailable', 'error'].includes(summary.status) ? 'warning' : 'quiet',
    retry: RETRY.has(summary.status),
  };
}

// `open` and `onToggle(open)`: whether the section is open; `onRetry(button)`.
export function renderSummary(host, summary, { h, t, open, onToggle, onRetry }) {
  const state = summaryState(summary, t);
  if (!state) { host.replaceChildren(); host.hidden = true; return; }
  const retry = state.retry ? h('button', { type: 'button', class: 'button summary-retry' }, t('retrySummary')) : null;
  retry?.addEventListener('click', () => onRetry(retry));
  const details = h('details', { open: !!open },
    h('summary', { class: 'summary-heading' }, t('summary')),
    state.text ? h('p', { class: 'summary-text' }, state.text) : null,
    state.note ? h('p', { class: `summary-note summary-${state.tone}`, dataset: { summary: summary.status } }, state.note) : null,
    retry);
  details.addEventListener('toggle', () => onToggle(details.hasAttribute('open')));
  host.hidden = false;
  host.replaceChildren(details);
}
