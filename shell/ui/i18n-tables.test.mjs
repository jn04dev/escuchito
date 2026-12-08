// Keys held in tables (UI-14). The lint reads only quoted keys in a call of `t`, so a key a
// module keeps in a table and passes to `t` later is checked here: every table is named
// below, and each of its keys must be in both dictionaries of the module's pair. A call of
// `t` whose key is not a quoted literal, anywhere in the new front end, must be one listed in
// TABLE_CALLS, so a new table fails this test until it is named here.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { DICTIONARIES } from './main.js';
import { BUTTON_LABELS, SLOT_LABELS } from './features/shell/layout.js';
import { BUSY, SHOWN } from './features/shell/banner.js';

const UI = path.dirname(fileURLToPath(import.meta.url));

const TABLES = [
  { module: 'features/shell/layout.js', table: 'BUTTON_LABELS', pair: 'shell', keys: Object.values(BUTTON_LABELS) },
  { module: 'features/shell/layout.js', table: 'SLOT_LABELS', pair: 'shell', keys: Object.values(SLOT_LABELS) },
  { module: 'features/shell/banner.js', table: 'SHOWN', pair: 'shell', keys: Object.values(SHOWN).flatMap(shown => [shown.title, shown.body, shown.action?.[0]]).filter(Boolean) },
  { module: 'features/shell/banner.js', table: 'BUSY', pair: 'shell', keys: Object.values(BUSY) },
];

// Each module's calls of `t` with a key that is not a quoted literal: the expression passed.
const TABLE_CALLS = {
  'features/shell/layout.js': ['key'],
  'features/shell/banner.js': ['shown.title', 'shown.body', 'actionWords'],
};

// The new front end's modules: what the lint checks, without the old front end it keeps.
function modules(folder = '') {
  const found = [];
  for (const item of fs.readdirSync(path.join(UI, folder), { withFileTypes: true })) {
    const name = folder ? `${folder}/${item.name}` : item.name;
    if (item.isDirectory()) { if (['core', 'ui', 'features', 'testing'].includes(name.split('/')[0])) found.push(...modules(name)); }
    else if (/\.m?js$/.test(item.name) && !/\.test\.m?js$/.test(item.name) && (folder || item.name === 'main.js')) found.push(name);
  }
  return found.sort();
}

test('every key of every table is in English and Spanish', () => {
  const missing = [];
  for (const { module, table, pair, keys } of TABLES) {
    assert.ok(keys.length > 0, `${module} ${table}`);
    for (const key of keys) for (const language of ['en', 'es']) {
      if (!Object.hasOwn(DICTIONARIES[pair][language], key)) missing.push(`${module} ${table}: "${key}" not in i18n/${pair}.${language}.js`);
    }
  }
  assert.deepEqual(missing, []);
});

test('every call of t with a key that is not quoted is one of the named tables', () => {
  const found = {};
  for (const module of modules()) {
    const source = fs.readFileSync(path.join(UI, module), 'utf8');
    const calls = [...source.matchAll(/\bt\(\s*(?!['"])([^,)]+)/g)].map(match => match[1].trim());
    if (calls.length) found[module] = [...new Set(calls)];
  }
  assert.deepEqual(found, TABLE_CALLS);
  assert.ok(modules().includes('features/shell/banner.js') && modules().includes('main.js'));
});
