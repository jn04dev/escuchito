// Recent's windows of days ("Show earlier days") while other reads are on their way: a page
// never outdates a full read, and a page that fails is not asked again by itself. The library
// feature mounted by the shell in the fake window, over the fake core (today is Friday 20
// November 2026).
import test from 'node:test';
import assert from 'node:assert/strict';
import { startInFakeWindow } from '../../testing/shell-window.js';
import * as library from './library.js';

const start = (options = {}) => startInFakeWindow({ ...options, overrides: { library } });
const recent = doc => doc.querySelector('[data-slot="recent"]');
const listedIds = doc => [...recent(doc).querySelectorAll('.recording')].map(node => Number(node.dataset.id));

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
const refused = () => Object.assign(new Error('LibraryError: refused'), { code: -32603 });
const shownDays = doc => [...recent(doc).querySelectorAll('.day')].map(day => day.dataset.day);
const moreDays = doc => recent(doc).querySelector('button[data-action="more-days"]');

test('a refresh on its way when "Show earlier days" is pressed is not thrown away: a recording moved to Deleted elsewhere leaves Recent', async () => {
  const hold = holding('library.days');
  const { doc, core, settle } = await start({ wrap: hold.wrap });
  assert.equal(listedIds(doc).includes(102), true);
  hold.on = true;
  await core.call('transcripts.batch', { ids: [102], action: 'delete' });
  await settle();
  moreDays(doc).click();
  await settle();
  assert.deepEqual(hold.held.map(({ params }) => 'before' in params), [false, true], 'the refresh, then the page, both on their way');
  await hold.release(settle);
  assert.equal(listedIds(doc).includes(102), false);
});

test('a page read for the list as it was is not joined to the list a refresh brought meanwhile: no day goes missing', async () => {
  const hold = holding('library.days');
  const { doc, core, settle } = await start({ wrap: hold.wrap });
  hold.on = true;
  await core.call('transcripts.batch', { ids: [199], action: 'restore' });   // Tuesday 17 November comes back, so the window ends a day later
  await settle();
  moreDays(doc).click();
  await settle();
  await hold.release(settle);
  const shown = shownDays(doc);
  const answer = await core.call('library.days', { limit: shown.length });
  assert.deepEqual(shown, answer.days.map(day => day.day), 'the newest days, none skipped');
});

test('a page outdated by a refresh that then fails leaves "Show earlier days" ready to press again', async () => {
  const hold = holding('library.days');
  const { doc, core, settle } = await start({ wrap: hold.wrap });
  hold.on = true;
  moreDays(doc).click();
  await settle();
  await core.call('transcripts.batch', { ids: [102], action: 'delete' });
  await settle();
  hold.on = false;
  const [page, refresh] = hold.held.splice(0);
  page.go();
  await settle();
  refresh.go(refused());
  await settle();
  assert.equal(moreDays(doc).disabled, false);
});

test('a page that fails is not asked again by itself while "Show earlier days" stays in view; a press asks again (deferred row 4)', async () => {
  const pages = [];
  const wrap = core => ({ ...core, call: async (method, params) => {
    if (method === 'library.days' && params?.before) { pages.push(params.before); throw refused(); }
    return core.call(method, params);
  } });
  const { doc, app, settle } = await start({ wrap });
  // A window whose observer reports the buttons it watches as in view when the test scrolls, as
  // a browser does for a button that stays on screen; Recent mounted again in it.
  const observers = [];
  doc.defaultView = { IntersectionObserver: class {
    constructor(report) { this.report = report; this.targets = new Set(); observers.push(this); }
    observe(target) { this.targets.add(target); }
    disconnect() { this.targets.clear(); }
  } };
  const host = doc.createElement('div');
  doc.body.append(host);
  library.mountRecent(host, app);
  for (let round = 0; round < 3; round += 1) {
    for (const observer of observers) observer.report([...observer.targets].map(target => ({ target, isIntersecting: true })));
    await settle();
  }
  assert.equal(pages.length, 1, 'asked once by scrolling, not again after it failed');
  host.querySelector('button[data-action="more-days"]').click();
  await settle();
  assert.equal(pages.length, 2, 'a press asks again');
});
