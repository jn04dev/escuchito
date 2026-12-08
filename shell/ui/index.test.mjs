import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { FEATURES } from './main.js';

const UI = new URL('./', import.meta.url);
const index = fs.readFileSync(new URL('index.html', UI), 'utf8');
const scripts = html => [...html.matchAll(/<script([^>]*)>/g)].map(m => m[1]);
const sheets = html => [...html.matchAll(/<link rel="stylesheet" href="([^"]+)"/g)].map(m => m[1]);

test('the window loads the new entry as a module, and the old front end not at all', () => {
  assert.match(index, /<script type="module" src="\.\/main\.js"><\/script>/);
  assert.doesNotMatch(index, /app\.js|styles\.css|resources\//);
  assert.match(index, /<div id="app"><\/div>/);
  assert.match(index, /<head>\s*<meta charset="utf-8" \/>/);
});

test('the theme is set before any stylesheet loads, so the first paint has the right colours', () => {
  const bootstrap = index.indexOf('<script src="./theme-bootstrap.js"></script>');
  assert.ok(bootstrap > 0);
  assert.ok(bootstrap < index.indexOf('<link rel="stylesheet"'));
  assert.equal(scripts(index).filter(attrs => !/type="module"/.test(attrs)).length, 1, 'one classic script: the bootstrap');
});

test('every stylesheet loads: the tokens first, then base, layout, the shell and each feature', () => {
  assert.deepEqual(sheets(index), ['./css/tokens.css', './css/base.css', './css/layout.css', './features/shell/shell.css',
    ...Object.keys(FEATURES).map(name => `./features/${name}/${name}.css`)]);
  for (const href of sheets(index)) assert.ok(fs.existsSync(new URL(href, UI)), href);
});

test('the fake page is the window\'s page over the fake bridge, and cannot drift from it', () => {
  const fake = fs.readFileSync(new URL('testing/fake.html', UI), 'utf8');
  const expected = index
    .replaceAll('="./', '="../')
    .replace('<script type="module" src="../main.js"></script>',
      '<script type="module">import { installFromPage } from \'./fake-tauri.js\'; installFromPage(window);</script>\n  <script type="module" src="../main.js"></script>');
  assert.equal(fake, expected);
});

test('the menu-bar panel still loads its own page, untouched until L21', () => {
  const compact = fs.readFileSync(new URL('compact.html', UI), 'utf8');
  assert.match(compact, /<script type="module" src="\.\/compact\.js"><\/script>/);
});
