// The search bar and its results (UI-2, UI-4, UI-5, LIB-2): the library feature mounted by the
// shell in the fake window, over the fake core (today is Friday 20 November 2026). The fake
// understands words, a known full name and today, yesterday, hoy, ayer and "YYYY-MM-DD"
// (fake-library.js); the core's whole phrase table is format.test.mjs's.
import test from 'node:test';
import assert from 'node:assert/strict';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { FakeEvent, keydown } from '../../testing/fake-dom.js';
import * as library from './library.js';
import { cutPart } from './results.js';

const start = (options = {}) => startInFakeWindow({ ...options, overrides: { library } });
const bar = doc => doc.querySelector('[data-slot="search"] input[data-search-input]');
const results = doc => doc.querySelector('[data-slot="recent"] .results');
const texts = nodes => [...nodes].map(node => node.textContent);

async function type(doc, settle, text, { enter = true } = {}) {
  const input = bar(doc);
  input.focus();
  input.value = text;
  input.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  if (enter) keydown(input, 'Enter');
  await settle();
}

test('words typed in the bar and Enter show the passages found, grouped by day, then recording, then passage, with the hit marked (LIB-2, UI-2)', async () => {
  const { doc, env, settle } = await start();
  await type(doc, settle, 'bakery');
  assert.equal(env.location.hash, '#/search/bakery');
  assert.equal(doc.querySelector('[data-slot="recent"] .recent-title').textContent, 'Search results');
  assert.equal(doc.querySelectorAll('[data-slot="recent"] .day').length, 1, 'the results stand in for the days');
  assert.equal(results(doc).querySelector('.results-total').textContent, '6 passages in 1 recording');
  assert.deepEqual([...results(doc).querySelectorAll('.day')].map(day => day.dataset.day), ['2026-10-31']);
  const day = results(doc).querySelector('.day');
  assert.equal(day.querySelector('.day-heading').textContent, 'Saturday 31 October');
  assert.equal(day.querySelector('.day-totals').textContent, '6 passages');
  const found = day.querySelector('.day-part[data-part="morning"] .recording[data-id="132"]');
  assert.equal(found.querySelector('.recording-title').textContent, 'Notes on the bakery order');
  const passages = found.querySelectorAll('.passage');
  assert.equal(passages.length, 6);
  const second = passages[1];
  assert.deepEqual(texts(second.querySelectorAll('.passage-context')), ['I wrote down three ideas about the bakery order.', 'Then the bakery order needs another look on Tuesday.']);
  assert.equal(second.querySelector('.passage-line .passage-text').textContent, 'That works, as long as the bakery order is ready at the weekend.');
  assert.equal(second.querySelector('.passage-time').textContent, '4:25');
  assert.deepEqual(texts(second.querySelectorAll('mark')), ['bakery']);
});

test('a passage opens its recording at its line (UI-5)', async () => {
  const { doc, env, settle } = await start();
  await type(doc, settle, 'bakery');
  const passage = results(doc).querySelectorAll('.passage')[1];
  assert.equal(passage.getAttribute('href'), '#/rec/132/1321%3A265.3');
  const click = new FakeEvent('click', { bubbles: true });
  passage.dispatchEvent(click);
  assert.equal(click.defaultPrevented, true, 'the route is set once, through the reader');
  assert.equal(env.location.hash, '#/rec/132/1321%3A265.3');
  await settle();
  assert.equal(results(doc).querySelectorAll('.passage').length, 6, 'the results stay beside the reader');
  assert.equal(bar(doc).value, 'bakery');
});

test('the search of a route opens with its text in the bar and its results shown', async () => {
  const { doc } = await start({ hash: '#/search/bakery' });
  assert.equal(bar(doc).value, 'bakery');
  assert.equal(results(doc).querySelectorAll('.passage').length, 6);
});

test('the chips show what was understood; removing one cuts its words out of the bar and searches again (UI-4)', async () => {
  const { doc, env, settle } = await start();
  await type(doc, settle, 'hoy lentil');
  const chips = results(doc).querySelectorAll('.search-chip');
  assert.deepEqual([...chips].map(chip => [chip.dataset.kind, chip.querySelector('.chip-text').textContent]), [['date', 'Friday 20 November'], ['words', 'lentil']]);
  assert.deepEqual([...results(doc).querySelectorAll('.recording')].map(node => Number(node.dataset.id)), [101, 102]);
  const remove = chips[0].querySelector('button');
  assert.equal(remove.getAttribute('aria-label'), 'Remove Friday 20 November');
  remove.click();
  await settle();
  assert.equal(bar(doc).value, 'lentil');
  assert.equal(env.location.hash, '#/search/lentil');
  assert.deepEqual([...results(doc).querySelectorAll('.search-chip')].map(chip => chip.dataset.kind), ['words']);
});

test('Esc in the bar clears the search and Recent comes back', async () => {
  const { doc, env, settle } = await start();
  await type(doc, settle, 'bakery');
  const esc = keydown(bar(doc), 'Escape');
  await settle();
  assert.equal(esc.defaultPrevented, true);
  assert.equal(bar(doc).value, '');
  assert.equal(env.location.hash, '#/');
  assert.equal(results(doc) === null, true, 'no results shown');
  assert.equal(doc.querySelectorAll('[data-slot="recent"] .day').length, 14);
  assert.equal(doc.querySelector('[data-slot="recent"] .recent-title').textContent, 'Recent');
});

test('typing searches by itself after a short pause, with no Enter', async () => {
  const { doc, env, settle } = await start();
  await type(doc, settle, 'bakery', { enter: false });
  assert.equal(env.location.hash, '', 'not while typing');
  await new Promise(done => setTimeout(done, 400));
  await settle();
  assert.equal(env.location.hash, '#/search/bakery');
  assert.equal(results(doc).querySelectorAll('.passage').length, 6);
});

test('a date alone lists that day\'s recordings as the library does, with no passages', async () => {
  const { doc, settle } = await start();
  await type(doc, settle, '2026-11-13');
  assert.equal(results(doc).querySelector('.results-total').textContent, '1 recording');
  assert.deepEqual([...results(doc).querySelectorAll('.recording')].map(node => Number(node.dataset.id)), [111]);
  assert.equal(results(doc).querySelector('.day-totals').textContent, '1 recording · 1 h 30 min');
  assert.equal(results(doc).querySelectorAll('.passage').length, 0);
});

test('a search that finds nothing says so', async () => {
  const { doc, settle } = await start();
  await type(doc, settle, 'zzz');
  assert.equal(results(doc).querySelector('.results-total').textContent, 'Nothing found.');
  assert.equal(results(doc).querySelectorAll('.day').length, 0);
});

test('a known person\'s name is a chip, each passage names its speaker, and "Show more results" reads the next page', async () => {
  const { doc, settle } = await start();
  await type(doc, settle, 'Ana Prueba');
  assert.deepEqual([...results(doc).querySelectorAll('.search-chip')].map(chip => [chip.dataset.kind, chip.querySelector('.chip-text').textContent]), [['person', 'Ana Prueba']]);
  assert.equal(results(doc).querySelector('.results-total').textContent, '104 passages in 2 recordings');
  assert.equal(results(doc).querySelectorAll('.passage').length, 50);
  assert.deepEqual(texts(results(doc).querySelectorAll('.passage-speaker')).slice(0, 2), ['Ana Prueba', 'Ana Prueba']);
  results(doc).querySelector('button[data-action="more-results"]').click();
  await settle();
  assert.equal(results(doc).querySelectorAll('.passage').length, 100);
  assert.equal(results(doc).querySelectorAll('.recording[data-id="111"]').length, 1, 'a recording that runs on into the next page stays one entry');
});

test('a chip is cut out by the core\'s count of characters, so a character outside the basic plane before it moves nothing (deferred row 58)', () => {
  // The core's parts for "𝄞 hoy lentil" (library.phrases, today 20 November 2026): "hoy" is
  // characters 2 to 5 and "lentil" 6 to 12; in UTF-16 units each starts one later.
  const text = '\u{1D11E} hoy lentil';
  assert.equal(cutPart(text, { kind: 'date', start: 2, end: 5 }), '\u{1D11E} lentil');
  assert.equal(cutPart(text, { kind: 'words', start: 6, end: 12 }), '\u{1D11E} hoy');
});

test('"Show recordings with no speech" holds for a search too (LIB-6)', async () => {
  const { doc, settle } = await start();
  await type(doc, settle, '2026-11-18');
  assert.equal(results(doc).querySelector('.results-total').textContent, 'Nothing found.');
  const toggle = doc.querySelector('[data-slot="recent"] input[data-action="show-no-speech"]');
  toggle.checked = true;
  toggle.dispatchEvent(new FakeEvent('change', { bubbles: true }));
  await settle();
  assert.deepEqual([...results(doc).querySelectorAll('.recording')].map(node => Number(node.dataset.id)), [105]);
});

// The core's replies to `method`, held while `hold.on` until each is let go (`go()`, or
// `go(error)` to refuse it), so a test chooses the order in which they land.
function holding(method) {
  const hold = { on: false, held: [] };
  hold.wrap = core => ({ ...core, call: async (name, params) => {
    if (hold.on && name === method) { const refused = await new Promise(go => hold.held.push({ params, go })); if (refused) throw refused; }
    return core.call(name, params);
  } });
  hold.release = async settle => { hold.on = false; for (const { go } of hold.held.splice(0)) { go(); await settle(); } };
  return hold;
}
const shownRecordings = doc => [...results(doc).querySelectorAll('.recording')].map(node => Number(node.dataset.id));

test('a refresh on its way when "Show more results" is pressed is not thrown away: a hit moved to Deleted elsewhere leaves the results', async () => {
  const hold = holding('library.search');
  const { doc, core, settle } = await start({ wrap: hold.wrap, hash: '#/search/Ana%20Prueba' });
  const [hit] = shownRecordings(doc);
  hold.on = true;
  await core.call('transcripts.batch', { ids: [hit], action: 'delete' });
  await settle();
  results(doc).querySelector('button[data-action="more-results"]').click();
  await settle();
  await hold.release(settle);
  assert.equal(shownRecordings(doc).includes(hit), false);
});

test('"Show more results" pressed while a new search is on its way leaves that search to answer: its results and its chips are shown', async () => {
  const hold = holding('library.search');
  const { doc, core, settle } = await start({ wrap: hold.wrap });
  await type(doc, settle, 'Ana Prueba');
  hold.on = true;
  await type(doc, settle, 'lentil');
  results(doc).querySelector('button[data-action="more-results"]').click();
  await settle();
  assert.deepEqual(hold.held.map(({ params }) => [params.text, params.offset ?? null]), [['lentil', null]], 'no page of the old search is asked');
  await hold.release(settle);
  assert.deepEqual([...results(doc).querySelectorAll('.search-chip')].map(chip => [chip.dataset.kind, chip.querySelector('.chip-text').textContent]), [['words', 'lentil']]);
  const answer = await core.call('library.search', { text: 'lentil' });
  assert.deepEqual(shownRecordings(doc), answer.days.flatMap(day => day.recordings.map(r => r.id)));
});

test('a page outdated by a refresh that then fails leaves "Show more results" ready to press again', async () => {
  const hold = holding('library.search');
  const { doc, core, settle } = await start({ wrap: hold.wrap, hash: '#/search/Ana%20Prueba' });
  const more = () => results(doc).querySelector('button[data-action="more-results"]');
  hold.on = true;
  more().click();
  await settle();
  await core.call('transcripts.batch', { ids: [102], action: 'delete' });
  await settle();
  hold.on = false;
  const [page, refresh] = hold.held.splice(0);
  page.go();
  await settle();
  refresh.go(Object.assign(new Error('LibraryError: refused'), { code: -32603 }));
  await settle();
  assert.equal(more().disabled, false);
});
