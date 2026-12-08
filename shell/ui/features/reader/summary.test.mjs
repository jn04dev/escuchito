import test from 'node:test';
import assert from 'node:assert/strict';
import { openReader, recordCalls } from './test-kit.mjs';
import { createFakeCore } from '../../testing/fake-core.js';

const summaryOf = reader => {
  const section = reader.querySelector('.reader-summary');
  if (!section || section.hidden) return null;
  return {
    text: section.querySelector('.summary-text')?.textContent ?? null,
    note: section.querySelector('.summary-note')?.textContent ?? null,
    retry: !!section.querySelector('.summary-retry'),
  };
};

// One recording's answer with its summary changed: what the core says for a state the
// synthetic library does not hold.
async function withSummary(id, summary) {
  const view = await createFakeCore({ schedule: fn => fn() }).call('library.recording', { id });
  return { handlers: { 'library.recording': () => ({ ...view, summary: { ...view.summary, ...summary } }) } };
}

test('the title and a collapsible summary; the reader remembers a summary closed (SUM-4)', async () => {
  const { reader, app, settle } = await openReader({ hash: '#/rec/101' });
  const details = reader.querySelector('.reader-summary details');
  assert.equal(details.hasAttribute('open'), true);
  assert.equal(details.querySelector('summary').textContent, 'Summary');
  assert.deepEqual(summaryOf(reader), { text: 'A short talk about the lentil recipe. The next step is at the weekend.', note: null, retry: false });
  details.removeAttribute('open');
  details.dispatchEvent(new (await import('../../testing/fake-dom.js')).FakeEvent('toggle'));
  app.router.navigate({ name: 'reader', id: 102, line: null });
  await settle();
  assert.equal(reader.querySelector('.reader-summary details').hasAttribute('open'), false);
});

test('each summary state of SUM-5 in its own words, with a retry action for the three', async () => {
  const stored = id => createFakeCore().data.recordings.find(r => r.id === id).summary.text;
  const cases = [
    [102, { text: stored(102), note: 'Part of this recording was filtered by Apple’s model and is not in the summary.', retry: true }],
    [104, { text: stored(104), note: 'Part of this recording could not be summarised.', retry: true }],
    [190, { text: null, note: 'No summary yet: Apple’s model did not answer.', retry: true }],
    [109, { text: null, note: 'No summary: Apple’s model filtered this recording.', retry: true }],
    [113, { text: null, note: 'The summary is being made.', retry: false }],
  ];
  assert.ok(stored(102) && stored(104));
  for (const [id, want] of cases) {
    const { reader } = await openReader({ hash: `#/rec/${id}` });
    assert.deepEqual(summaryOf(reader), want, `recording ${id}`);
  }
});

test('with Apple\'s model unavailable, the reader says why and where to turn it on, and that it tries again by itself (SUM-2)', async () => {
  const { reader } = await openReader({ hash: '#/rec/114' });   // the read model's reason: appleIntelligenceNotEnabled
  assert.deepEqual(summaryOf(reader), {
    text: null, retry: true,
    note: 'No summary: Apple Intelligence is turned off. To turn it on, open System Settings, then Apple Intelligence & Siri. Escuchito tries again every hour.',
  });
  const unnamed = await openReader({ hash: '#/rec/114', core: await withSummary(114, { reason: null }) });
  assert.deepEqual(summaryOf(unnamed.reader), {
    text: null, retry: true,
    note: 'No summary: Apple Intelligence is off or not available on this Mac. To turn it on, open System Settings, then Apple Intelligence & Siri. Escuchito tries again every hour.',
  });
});

test('each reason macOS gives for the model being unavailable has its own words, the unknown one ("other") too (L08 deferred row 5)', async () => {
  const words = {
    appleIntelligenceNotEnabled: 'No summary: Apple Intelligence is turned off. To turn it on, open System Settings, then Apple Intelligence & Siri. Escuchito tries again every hour.',
    deviceNotEligible: 'No summary: this Mac does not support Apple Intelligence, so Escuchito cannot make summaries on it. Transcripts are not affected.',
    modelNotReady: 'No summary yet: Apple Intelligence is still getting its model ready. Escuchito tries again every hour.',
    assetsUnavailable: 'No summary yet: Apple’s model files are not available on this Mac right now. Check System Settings, then Apple Intelligence & Siri. Escuchito tries again every hour.',
    other: 'No summary: Apple Intelligence is unavailable, for a reason macOS did not name. Check System Settings, then Apple Intelligence & Siri. Escuchito tries again every hour.',
  };
  for (const [reason, note] of Object.entries(words)) {
    const { reader } = await openReader({ hash: '#/rec/114', core: await withSummary(114, { status: 'unavailable', reason }) });
    assert.equal(summaryOf(reader).note, note, reason);
  }
});

test('a summary helper that cannot start reads as a fault in the installation, not as Apple Intelligence being off (L08 deferred row 12)', async () => {
  const message = { status: 'unavailable', error: 'the summary helper cannot start: No such file or directory', reason: null };
  const want = 'No summary: Escuchito’s summary helper is missing or cannot start. This is a fault in the installation, not a setting; installing Escuchito again should fix it.';
  for (const summary of [message, { ...message, reason: 'helperMissing' }]) {
    const { reader } = await openReader({ hash: '#/rec/114', core: await withSummary(114, summary) });
    assert.equal(summaryOf(reader).note, want);
  }
});

test('a failed attempt and "no conversation" each say so; a recording with no summary state shows no summary', async () => {
  const failed = await openReader({ hash: '#/rec/114', core: await withSummary(114, { status: 'error', error: 'Traceback' }) });
  assert.deepEqual(summaryOf(failed.reader), { text: null, note: 'The summary could not be made.', retry: true });
  const none = await openReader({ hash: '#/rec/114', core: await withSummary(114, { status: 'no_conversation' }) });
  assert.deepEqual(summaryOf(none.reader), { text: null, note: 'No summary: there was no conversation to summarise.', retry: false });
  const empty = await openReader({ hash: '#/rec/105' });
  assert.equal(summaryOf(empty.reader), null);
});

test('Try again asks library.retry_summary and shows the summary as being made', async () => {
  const calls = [];
  const { reader, settle } = await openReader({ hash: '#/rec/109', wrap: recordCalls(calls) });
  reader.querySelector('.summary-retry').click();
  await settle();
  assert.deepEqual(calls.filter(([method]) => method === 'library.retry_summary'), [['library.retry_summary', { id: 109 }]]);
  assert.deepEqual(summaryOf(reader), { text: null, note: 'The summary is being made.', retry: false });
});

test('in Spanish the summary states read in Spanish', async () => {
  const { reader } = await openReader({ hash: '#/rec/102', core: { settings: { language: 'es' } } });
  assert.equal(reader.querySelector('.reader-summary summary').textContent, 'Resumen');
  assert.equal(summaryOf(reader).note, 'Parte de esta grabación fue filtrada por el modelo de Apple y no está en el resumen.');
});
