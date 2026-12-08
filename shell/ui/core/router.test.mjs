import test from 'node:test';
import assert from 'node:assert/strict';
import { createRouter, formatRoute, parseRoute } from './router.js';

test('each hash names one view', () => {
  assert.deepEqual(parseRoute(''), { name: 'home' });
  assert.deepEqual(parseRoute('#/'), { name: 'home' });
  assert.deepEqual(parseRoute('#/rec/12'), { name: 'reader', id: 12, line: null });
  assert.deepEqual(parseRoute('#/rec/12/340%3A12.5'), { name: 'reader', id: 12, line: '340:12.5' });
  assert.deepEqual(parseRoute('#/search/3%20de%20octubre%20contrato'), { name: 'search', text: '3 de octubre contrato' });
  assert.deepEqual(parseRoute('#/settings'), { name: 'settings', section: null });
  assert.deepEqual(parseRoute('#/settings/transcription'), { name: 'settings', section: 'transcription' });
  assert.deepEqual(parseRoute('#/deleted'), { name: 'deleted' });
  assert.deepEqual(parseRoute('#/health'), { name: 'health' });
});

test('a hash that names nothing, or a recording that cannot exist, is the home view', () => {
  for (const hash of ['#/nowhere', '#/rec/0', '#/rec/-3', '#/rec/abc', '#/rec/1.5', '#/settings/Bad Section', '#/search/%E0%A4%A', '#/rec/2/%E0%A4%A']) {
    assert.deepEqual(parseRoute(hash), { name: 'home' }, hash);
  }
});

test('formatting a route and reading it back gives the same route', () => {
  for (const route of [
    { name: 'home' },
    { name: 'reader', id: 7, line: null },
    { name: 'reader', id: 7, line: '18:0.48' },
    { name: 'search', text: 'martes / 3 oct #2' },
    { name: 'settings', section: null },
    { name: 'settings', section: 'day-parts' },
    { name: 'deleted' },
    { name: 'health' },
  ]) assert.deepEqual(parseRoute(formatRoute(route)), route);
});

function windowWithHash(hash = '') {
  const listeners = [];
  const env = {
    location: {
      get hash() { return hash; },
      set hash(value) { const next = value.startsWith('#') ? value : `#${value}`; if (next !== hash) { hash = next; listeners.forEach(fn => fn()); } },
    },
    addEventListener: (type, fn) => type === 'hashchange' && listeners.push(fn),
    removeEventListener: (type, fn) => listeners.splice(listeners.indexOf(fn), 1),
  };
  return env;
}

test('navigate moves the hash and every listener hears the new route once', () => {
  const env = windowWithHash('#/settings');
  const router = createRouter(env);
  const heard = [];
  router.on(route => heard.push(route));
  router.start();
  assert.deepEqual(router.current(), { name: 'settings', section: null });
  router.navigate({ name: 'reader', id: 3, line: null });
  router.navigate({ name: 'reader', id: 3, line: null });
  router.navigate('#/deleted');
  assert.equal(env.location.hash, '#/deleted');
  assert.deepEqual(heard, [{ name: 'reader', id: 3, line: null }, { name: 'deleted' }]);
});

test('a hash typed by the user (a hashchange) is heard too, and stop ends listening', () => {
  const env = windowWithHash();
  const router = createRouter(env);
  const heard = [];
  router.on(route => heard.push(route.name));
  router.start();
  env.location.hash = '#/health';
  router.stop();
  env.location.hash = '#/deleted';
  assert.deepEqual(heard, ['health']);
});
