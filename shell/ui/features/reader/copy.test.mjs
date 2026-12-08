import test from 'node:test';
import assert from 'node:assert/strict';
import { fakeWindow, openReader } from './test-kit.mjs';
import { FakeEvent } from '../../testing/fake-dom.js';
import { cleanText } from './copy.js';

const FIRST_TWO = 'Leo Ejemplo\nLet us check the lentil recipe again at the weekend.\n\nSpeaker 3\nFine, we leave the lentil recipe as it is for now.\n\n';
const toasts = doc => [...doc.querySelectorAll('.toast')].map(toast => toast.textContent);

test('Copy transcript puts the whole text on the clipboard, each turn under its speaker\'s name, and says so (UI-7, SAT-18)', async () => {
  const { reader, copied, doc, settle } = await openReader({ hash: '#/rec/101' });
  reader.querySelector('.reader-copy').click();
  await settle();
  assert.equal(copied.length, 1);
  assert.ok(copied[0].startsWith(FIRST_TWO), copied[0].slice(0, 200));
  assert.equal(copied[0].split('\n\n').length, reader.querySelectorAll('.turn').length);
  assert.deepEqual(toasts(doc), ['Transcript copied']);
});

test('a recording with no speakers copies its lines with no names; in Spanish a speaker\'s number is in Spanish', async () => {
  const plain = await openReader({ hash: '#/rec/190' });
  plain.reader.querySelector('.reader-copy').click();
  await plain.settle();
  assert.ok(plain.copied[0].startsWith('We could move the paint samples to next week.\n\nI wrote down three ideas about the paint samples.\n\n'));
  assert.ok(!plain.copied[0].includes('['), 'speech only: no marker or notice lines');
  const spanish = await openReader({ hash: '#/rec/101', core: { settings: { language: 'es' } } });
  spanish.reader.querySelector('.reader-copy').click();
  await spanish.settle();
  assert.ok(spanish.copied[0].includes('\n\nHablante 3\n'));
});

test('each turn has a copy action, which copies that turn\'s words', async () => {
  const { reader, copied, doc, settle } = await openReader({ hash: '#/rec/101' });
  const second = reader.querySelectorAll('.turn')[1];
  assert.equal(second.querySelector('.turn-copy').getAttribute('aria-label'), 'Copy this turn');
  second.querySelector('.turn-copy').click();
  await settle();
  assert.deepEqual(copied, ['Fine, we leave the lentil recipe as it is for now.']);
  assert.deepEqual(toasts(doc), ['Copied']);
});

test('a hand selection copies clean text: names and words, no times, buttons or speaker controls', async () => {
  const { reader, window } = await openReader({ hash: '#/rec/101' });
  const transcript = reader.querySelector('.reader-transcript');
  const turns = [...transcript.querySelectorAll('.turn')].slice(0, 2);
  // What the browser's selection holds: here the first two turns whole (a range's contents).
  const fragment = { childNodes: turns };
  window.getSelection = () => ({ isCollapsed: false, rangeCount: 1, getRangeAt: () => ({ cloneContents: () => fragment }) });
  const put = [];
  const event = new FakeEvent('copy', { bubbles: true, clipboardData: { setData: (type, text) => put.push([type, text]) } });
  transcript.querySelector('.piece').dispatchEvent(event);
  assert.equal(event.defaultPrevented, true);
  assert.deepEqual(put, [['text/plain', FIRST_TWO.trim()]]);
});

test('clean text keeps the words of a selection inside one line, and drops a turn\'s controls', async () => {
  const { reader, doc } = await openReader({ hash: '#/rec/101' });
  const turn = reader.querySelector('.turn');
  const actions = turn.querySelector('[data-turn-actions]');
  actions.append(doc.createTextNode('Name this speaker'));
  assert.equal(cleanText(turn), 'Leo Ejemplo\nLet us check the lentil recipe again at the weekend.');
  assert.equal(cleanText({ childNodes: [doc.createTextNode('  part of   a line ')] }), 'part of a line');
});

test('with no clipboard to write to, the reader says it could not copy', async () => {
  const { reader, doc, settle } = await openReader({ hash: '#/rec/101', window: fakeWindow({ clipboard: false }) });
  reader.querySelector('.reader-copy').click();
  await settle();
  assert.deepEqual(toasts(doc), ['Could not copy to the clipboard.']);
});
