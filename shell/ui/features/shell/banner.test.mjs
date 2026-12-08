import test from 'node:test';
import assert from 'node:assert/strict';
import { createDocument } from '../../testing/fake-dom.js';
import { dom } from '../../ui/dom.js';
import { strictI18n } from '../../testing/strict-i18n.js';
import en from '../../i18n/shell.en.js';
import es from '../../i18n/shell.es.js';
import { globalStates, renderBanners } from './banner.js';

const fine = {
  coreStopped: false,
  status: { transcription_stopped: false },
  health: { checks: [{ id: 'disk', status: 'ok' }, { id: 'model', status: 'ok', detail: 'found' }] },
  storage: { disk: { free_bytes: 182e9, floor_gb: 5, low: false } },
  route: { name: 'home' },
};
const ids = inputs => globalStates({ ...fine, ...inputs }).map(state => state.id);
const model = (status, detail = '') => ({ health: { checks: [{ id: 'model', status, detail }] } });

test('nothing shows while all is well', () => {
  assert.deepEqual(ids({}), []);
});

test('the core stopped shows alone: nothing else it told us still holds (W12)', () => {
  assert.deepEqual(ids({ coreStopped: true, status: { transcription_stopped: true }, ...model('warning'), storage: { disk: { low: true } } }), ['core-stopped']);
});

test('transcription stopped comes from the status ENG-12 sets', () => {
  assert.deepEqual(ids({ status: { transcription_stopped: true } }), ['transcription-stopped']);
  assert.deepEqual(ids({ status: { transcription_stopped: false, processes: { worker: false } } }), [], 'a worker between restarts is not yet stopped');
});

test('the model check of health says whether no model is installed or it failed to load (MOD-6, row 17)', () => {
  assert.deepEqual(ids(model('warning')), ['no-model']);
  const [failed] = globalStates({ ...fine, ...model('error', 'The speech model failed to load (out of memory)') });
  assert.deepEqual([failed.id, failed.detail], ['model-failed', 'The speech model failed to load (out of memory)']);
  assert.deepEqual(ids({ health: null }), [], 'no answer yet is not a missing model');
});

test('low disk shows on the home screen only, with the space free and the floor (AUD-8)', () => {
  const low = { storage: { disk: { free_bytes: 3.2e9, floor_gb: 5, low: true } } };
  for (const name of ['home', 'search', 'reader']) assert.deepEqual(ids({ ...low, route: { name } }), ['low-disk'], name);
  for (const name of ['settings', 'deleted', 'health']) assert.deepEqual(ids({ ...low, route: { name } }), [], name);
  const [state] = globalStates({ ...fine, ...low });
  assert.deepEqual([state.free_bytes, state.floor_gb], [3.2e9, 5]);
});

test('several states show in one order: transcription, then the model, then the disk', () => {
  assert.deepEqual(ids({ status: { transcription_stopped: true }, ...model('warning'), storage: { disk: { free_bytes: 1e9, floor_gb: 5, low: true } } }),
    ['transcription-stopped', 'no-model', 'low-disk']);
});

function draw(states, language = 'en') {
  const doc = createDocument();
  const host = doc.createElement('div');
  const i18n = strictI18n({ shell: { en, es } });
  i18n.setLanguage(language);
  const pressed = [];
  const actions = { retryCore: () => pressed.push('retry'), restartTranscription: () => pressed.push('restart'), openModelSettings: () => pressed.push('model') };
  renderBanners(host, states, { ...dom(doc), t: i18n.forModule('shell'), locale: i18n.locale(), actions });
  return { host, pressed };
}

test('each banner says what happened, in the app\'s language, with its one action', () => {
  const states = globalStates({ ...fine, status: { transcription_stopped: true }, ...model('warning'), storage: { disk: { free_bytes: 3.2e9, floor_gb: 5, low: true } } });
  const { host, pressed } = draw(states);
  const banners = [...host.querySelectorAll('.banner')];
  assert.deepEqual(banners.map(banner => banner.dataset.state), ['transcription-stopped', 'no-model', 'low-disk']);
  assert.deepEqual(banners.map(banner => banner.className), ['banner banner-danger', 'banner banner-warning', 'banner banner-warning']);
  assert.ok(banners.every(banner => banner.querySelector('svg')));
  assert.equal(banners[0].querySelector('.banner-title').textContent, en.transcriptionStoppedTitle);
  assert.match(banners[2].querySelector('.banner-body').textContent, /3\.2 GB/);
  assert.match(banners[2].querySelector('.banner-body').textContent, /5 GB/);
  for (const banner of banners) banner.querySelector('button')?.click();
  assert.deepEqual(pressed, ['restart', 'model']);
  assert.equal(banners[2].querySelector('button'), null, 'low disk asks nothing of the user');
});

test('the core stopped is an alert with Retry connection; a failed model shows the core\'s detail', () => {
  const stopped = draw(globalStates({ ...fine, coreStopped: true }), 'es');
  const banner = stopped.host.querySelector('.banner');
  assert.equal(banner.getAttribute('role'), 'alert');
  assert.equal(banner.querySelector('.banner-title').textContent, es.coreStoppedTitle);
  banner.querySelector('button').click();
  assert.deepEqual(stopped.pressed, ['retry']);
  const failed = draw(globalStates({ ...fine, ...model('error', 'The speech model failed to load') }));
  assert.equal(failed.host.querySelector('.banner-detail').textContent, 'The speech model failed to load');
});

test('a banner that is busy disables its action and says so', () => {
  const states = globalStates({ ...fine, status: { transcription_stopped: true } }).map(state => ({ ...state, busy: true }));
  const { host } = draw(states);
  const button = host.querySelector('button');
  assert.equal(button.disabled, true);
  assert.equal(button.textContent, en.restarting);
});

test('every banner, busy or not, renders in English and Spanish through the strict translator (keys held in a table)', () => {
  const all = globalStates({ ...fine, coreStopped: false, status: { transcription_stopped: true }, ...model('error', 'x'), storage: { disk: { free_bytes: 1e9, floor_gb: 5, low: true } } })
    .concat(globalStates({ ...fine, ...model('warning') }), globalStates({ ...fine, coreStopped: true }));
  assert.deepEqual(all.map(state => state.id).sort(), ['core-stopped', 'low-disk', 'model-failed', 'no-model', 'transcription-stopped']);
  for (const language of ['en', 'es']) {
    for (const busy of [false, true]) {
      const { host } = draw(all.map(state => ({ ...state, busy })), language);
      const words = [...host.querySelectorAll('.banner-title, .banner-body, button')].map(node => node.textContent);
      assert.equal(words.length, 14, language);
      assert.ok(words.every(Boolean), `${language}: ${words.join(' | ')}`);
    }
  }
});
