// The words the library draws from what the core said: the chips of what the search bar
// understood (UI-4, SAT-14's golden table), day headings and durations. The parts below are
// the core's own answers (library.phrases.understand through the search service's `_part`)
// for the golden phrases of SAT-14, today being Tuesday 17 November 2026; the last test asks
// the core again where its Python is present, so the kept parts cannot drift.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { strictTranslator } from '../../testing/strict-i18n.js';
import { DICTIONARIES } from '../../main.js';
import { chipText, dayHeading, durationText } from './format.js';

const TODAY = '2026-11-17';
const date = (text, first, last) => ({ kind: 'date', start: 0, end: text.length, text, first, last });
// [typed, the core's parts]: the core's answer, kept as it gave it.
const GOLDEN = [
  ['tuesday', [date('tuesday', '2026-11-10', '2026-11-10')]],
  ['martes', [date('martes', '2026-11-10', '2026-11-10')]],
  ['last tuesday', [date('last tuesday', '2026-11-10', '2026-11-10')]],
  ['el martes pasado', [date('el martes pasado', '2026-11-10', '2026-11-10')]],
  ['today', [date('today', '2026-11-17', '2026-11-17')]],
  ['hoy', [date('hoy', '2026-11-17', '2026-11-17')]],
  ['yesterday', [date('yesterday', '2026-11-16', '2026-11-16')]],
  ['ayer', [date('ayer', '2026-11-16', '2026-11-16')]],
  ['3 october', [date('3 october', '2026-10-03', '2026-10-03')]],
  ['october 3', [date('october 3', '2026-10-03', '2026-10-03')]],
  ['3rd of october', [date('3rd of october', '2026-10-03', '2026-10-03')]],
  ['3 oct', [date('3 oct', '2026-10-03', '2026-10-03')]],
  ['3 de octubre', [date('3 de octubre', '2026-10-03', '2026-10-03')]],
  ['october', [date('october', '2026-10-01', '2026-10-31')]],
  ['octubre', [date('octubre', '2026-10-01', '2026-10-31')]],
  ['december', [date('december', '2025-12-01', '2025-12-31')]],
  ['diciembre', [date('diciembre', '2025-12-01', '2025-12-31')]],
  ['this week', [date('this week', '2026-11-16', '2026-11-17')]],
  ['esta semana', [date('esta semana', '2026-11-16', '2026-11-17')]],
  ['last week', [date('last week', '2026-11-09', '2026-11-15')]],
  ['la semana pasada', [date('la semana pasada', '2026-11-09', '2026-11-15')]],
  ['october contract', [date('october', '2026-10-01', '2026-10-31'), { kind: 'words', start: 8, end: 16, text: 'contract', words: 'contract' }]],
];
// SAT-14's "Understood" column, word for word, and the same readings in Spanish.
const UNDERSTOOD = {
  tuesday: ['Tuesday 10 November', 'Martes 10 de noviembre'],
  martes: ['Tuesday 10 November', 'Martes 10 de noviembre'],
  'last tuesday': ['Tuesday 10 November', 'Martes 10 de noviembre'],
  'el martes pasado': ['Tuesday 10 November', 'Martes 10 de noviembre'],
  today: ['Tuesday 17 November', 'Martes 17 de noviembre'],
  hoy: ['Tuesday 17 November', 'Martes 17 de noviembre'],
  yesterday: ['Monday 16 November', 'Lunes 16 de noviembre'],
  ayer: ['Monday 16 November', 'Lunes 16 de noviembre'],
  '3 october': ['Saturday 3 October', 'Sábado 3 de octubre'],
  'october 3': ['Saturday 3 October', 'Sábado 3 de octubre'],
  '3rd of october': ['Saturday 3 October', 'Sábado 3 de octubre'],
  '3 oct': ['Saturday 3 October', 'Sábado 3 de octubre'],
  '3 de octubre': ['Saturday 3 October', 'Sábado 3 de octubre'],
  october: ['1 to 31 October', 'Del 1 al 31 de octubre'],
  octubre: ['1 to 31 October', 'Del 1 al 31 de octubre'],
  december: ['1 to 31 December 2025', 'Del 1 al 31 de diciembre de 2025'],
  diciembre: ['1 to 31 December 2025', 'Del 1 al 31 de diciembre de 2025'],
  'this week': ['Monday 16 to Tuesday 17 November', 'Del lunes 16 al martes 17 de noviembre'],
  'esta semana': ['Monday 16 to Tuesday 17 November', 'Del lunes 16 al martes 17 de noviembre'],
  'last week': ['Monday 9 to Sunday 15 November', 'Del lunes 9 al domingo 15 de noviembre'],
  'la semana pasada': ['Monday 9 to Sunday 15 November', 'Del lunes 9 al domingo 15 de noviembre'],
};
const LOCALE = { en: 'en-US', es: 'es-MX' };
const context = language => ({ t: strictTranslator(DICTIONARIES, 'library', language), locale: LOCALE[language], today: TODAY });

test('each golden date of SAT-14 reads on its chip as the spec\'s "Understood" column, in English and Spanish', () => {
  for (const [at, language] of ['en', 'es'].entries()) {
    const read = Object.fromEntries(GOLDEN.filter(([typed]) => typed in UNDERSTOOD).map(([typed, parts]) => [typed, chipText(parts[0], context(language))]));
    assert.deepEqual(read, Object.fromEntries(Object.entries(UNDERSTOOD).map(([typed, both]) => [typed, both[at]])), language);
  }
});

test('"october contract" gives a date chip for October and a words chip for "contract"', () => {
  const [, parts] = GOLDEN.find(([typed]) => typed === 'october contract');
  assert.deepEqual(parts.map(part => chipText(part, context('en'))), ['1 to 31 October', 'contract']);
});

test('a range across two months names both months, and across two years both years', () => {
  const span = (first, last) => chipText(date('x', first, last), context('en'));
  assert.equal(span('2026-09-28', '2026-10-04'), 'Monday 28 September to Sunday 4 October');
  assert.equal(span('2025-12-29', '2026-01-04'), 'Monday 29 December 2025 to Sunday 4 January 2026');
  assert.equal(span('2026-02-01', '2026-02-28'), '1 to 28 February');
  assert.equal(chipText(date('x', '2025-10-03', '2025-10-03'), context('es')), 'Viernes 3 de octubre de 2025');
});

test('a person\'s chip reads the person\'s name, and a quoted phrase keeps its quotes', () => {
  const t = context('en');
  assert.equal(chipText({ kind: 'person', start: 0, end: 3, text: 'ana', person_id: 1, name: 'Ana Prueba' }, t), 'Ana Prueba');
  assert.equal(chipText({ kind: 'words', start: 0, end: 16, text: '"rental numbers"', words: 'rental numbers' }, t), '“rental numbers”');
});

test('a day reads Today and Yesterday, else its weekday and date, with the year only when it is not this year\'s', () => {
  const en = context('en');
  const es = context('es');
  assert.deepEqual(['2026-11-17', '2026-11-16', '2026-11-13', '2025-12-30'].map(day => dayHeading(day, en)),
    ['Today', 'Yesterday', 'Friday 13 November', 'Tuesday 30 December 2025']);
  assert.deepEqual(['2026-11-17', '2026-11-16', '2026-11-13'].map(day => dayHeading(day, es)), ['Hoy', 'Ayer', 'Viernes 13 de noviembre']);
});

test('a duration reads in seconds under a minute, minutes under an hour, else hours and minutes', () => {
  const { t } = context('en');
  assert.deepEqual([0, 42, 60, 1530, 3600, 4320, 86400].map(seconds => durationText(seconds, t)),
    ['0 s', '42 s', '1 min', '26 min', '1 h', '1 h 12 min', '24 h']);
});

// The core's half: what it understands of each golden phrase today. Point
// ESCUCHITO_CORE_PYTHON at the core Python environment to run this cross-check.
const HERE = path.dirname(fileURLToPath(import.meta.url));
const ASK = `
import json, sys
from datetime import date
from escuchito_core.library import phrases, service
today = date.fromisoformat(sys.argv[1])
print(json.dumps([[c, [service._part(p) for p in phrases.understand(c, today, []).parts]] for c in json.loads(sys.argv[2])]))
`;

test('the kept parts are what the core understands of each golden phrase now', t => {
  const python = process.env.ESCUCHITO_CORE_PYTHON || null;
  if (!python) { t.skip('no core Python: set ESCUCHITO_CORE_PYTHON to ask the core'); return; }
  const run = spawnSync(python, ['-B', '-c', ASK, TODAY, JSON.stringify(GOLDEN.map(([typed]) => typed))], {
    cwd: path.join(HERE, '..', '..', '..', '..', 'core'), encoding: 'utf8', env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' }, timeout: 60_000,
  });
  assert.equal(run.status, 0, run.stderr);
  assert.deepEqual(JSON.parse(run.stdout), GOLDEN);
});
