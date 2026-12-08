// The library in Spanish (UI-14): every view drawn with the core's language set to Spanish,
// through the strict dictionaries of the fake window (a key missing in Spanish throws, never
// falls back to English), and a change of language drawing it again.
import test from 'node:test';
import assert from 'node:assert/strict';
import { startInFakeWindow } from '../../testing/shell-window.js';
import { FakeEvent, keydown } from '../../testing/fake-dom.js';
import * as library from './library.js';

const start = (options = {}) => startInFakeWindow({ ...options, overrides: { library } });
const recent = doc => doc.querySelector('[data-slot="recent"]');
const texts = nodes => [...nodes].map(node => node.textContent);

test('Recent, the calendar, a search and Deleted speak Spanish when the core\'s language is Spanish', async () => {
  const { doc, env, settle } = await start({ core: { settings: { language: 'es' } } });
  assert.equal(recent(doc).querySelector('.recent-title').textContent, 'Recientes');
  assert.equal(recent(doc).querySelector('label.switch').textContent, 'Mostrar grabaciones sin voz');
  const today = recent(doc).querySelector('.day');
  assert.equal(today.querySelector('.day-heading').textContent, 'Hoy');
  assert.equal(today.querySelector('.day-totals').textContent, '3 grabaciones · 59 min');
  assert.equal(today.querySelector('.day-badge').textContent, 'VIE20');
  assert.deepEqual(texts(today.querySelectorAll('.day-part-name')), ['Mañana', 'Tarde']);
  assert.deepEqual(texts(recent(doc).querySelectorAll('.recording[data-id="108"] .meta')), ['Colgante', 'Reloj del colgante', 'Importada 11:05']);
  assert.deepEqual(texts(recent(doc).querySelectorAll('.recording[data-id="115"] .meta')), ['Colgante', 'mié 11 nov', 'Reloj del Mac']);
  const calendar = doc.querySelector('[data-slot="calendar"]');
  assert.equal(calendar.querySelector('.calendar-month').textContent, 'Noviembre de 2026');
  assert.deepEqual(texts(calendar.querySelectorAll('.calendar-weekday')), ['lun', 'mar', 'mié', 'jue', 'vie', 'sáb', 'dom']);
  assert.equal(calendar.querySelector('button[data-day="2026-11-20"]').getAttribute('aria-label'), 'Viernes 20 de noviembre: 3 grabaciones, 59 min');

  const input = doc.querySelector('[data-search-input]');
  input.value = 'hoy lentil';
  input.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  keydown(input, 'Enter');
  await settle();
  assert.deepEqual(texts(recent(doc).querySelectorAll('.search-chip .chip-text')), ['Viernes 20 de noviembre', 'lentil']);
  assert.equal(recent(doc).querySelector('.results-total').textContent, '18 pasajes en 2 grabaciones');

  env.location.hash = '#/deleted';
  await settle();
  const page = doc.querySelector('[data-slot="page"]');
  assert.equal(page.querySelector('.deleted-title').textContent, 'Eliminadas');
  assert.equal(page.querySelector('.deleted-help').textContent, 'Las grabaciones quedan en Eliminadas 30 días; después sus archivos pasan a la Papelera del Mac.');
  assert.deepEqual(texts(page.querySelectorAll('.recording button[data-action="restore"]')), ['Restaurar', 'Restaurar']);
});

test('a change of language draws the library again in the new language', async () => {
  const { doc, core, settle } = await start();
  assert.equal(recent(doc).querySelector('.day-heading').textContent, 'Today');
  await core.call('settings.set', { values: { language: 'es' } });
  await settle();
  assert.equal(recent(doc).querySelector('.day-heading').textContent, 'Hoy');
  assert.equal(doc.querySelector('[data-slot="calendar"] .calendar-month').textContent, 'Noviembre de 2026');
});
