import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const UI = path.dirname(fileURLToPath(import.meta.url));
const OLD = ['app.js', 'compact.js', 'compact-resources.js', 'library.js', 'resources'];

function run(root) {
  const out = spawnSync(process.execPath, [path.join(root, 'lint.mjs')], { encoding: 'utf8' });
  return { status: out.status, lines: out.stdout.trim().split('\n').filter(Boolean), stderr: out.stderr };
}

function tempTree(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'l16-lint-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  return root;
}

// A small tree of its own: the lint, one shell module and one feature module.
function fixture(t, files) {
  const root = tempTree(t);
  fs.copyFileSync(path.join(UI, 'lint.mjs'), path.join(root, 'lint.mjs'));
  const all = {
    'i18n/shell.en.js': "export default { close: 'Close' };\n",
    'i18n/shell.es.js': "export default { close: 'Cerrar' };\n",
    'core/thing.js': "export const label = t => t('close');\n",
    'i18n/library.en.js': "export default { found: '{count} found' };\n",
    'i18n/library.es.js': "export default { found: '{count} encontradas' };\n",
    'features/library/library.js': "export const label = t => t('found', { count: 2 });\n",
    ...files,
  };
  for (const [name, text] of Object.entries(all)) {
    if (text === null) continue;
    fs.mkdirSync(path.dirname(path.join(root, name)), { recursive: true });
    fs.writeFileSync(path.join(root, name), text);
  }
  return root;
}

test('the real tree passes, with one ok line per module and compact.js, with the old app.js gone', () => {
  const { status, lines, stderr } = run(UI);
  assert.equal(status, 0, stderr);
  assert.ok(lines.every(line => line.startsWith('i18n ok (')), lines.join('\n'));
  assert.ok(!lines.some(line => /\(app\.js\)/.test(line)), 'old app.js is retired');
  assert.ok(lines.some(line => /^i18n ok \(compact\.js\): \d+ keys, \d+ references$/.test(line)));
  assert.ok(lines.some(line => line.startsWith('i18n ok (core/i18n.js): shell, ')));
  assert.ok(!lines.some(line => /\.test\.mjs|lint\.mjs|\(library\.js\)/.test(line)), 'tests, the lint and old helpers are not modules');
});

test('with the old front end gone the lint still passes and loads none of it (I12)', t => {
  const root = tempTree(t);
  fs.cpSync(UI, root, { recursive: true, filter: source => !OLD.includes(path.relative(UI, source)) });
  for (const name of OLD) assert.equal(fs.existsSync(path.join(root, name)), false);
  const { status, lines, stderr } = run(root);
  assert.equal(status, 0, stderr);
  assert.ok(!lines.some(line => /\((app|compact)\.js\)/.test(line)), lines.join('\n'));
  assert.ok(lines.some(line => line.startsWith('i18n ok (core/i18n.js): ')));
});

test('a feature module is checked against its own folder\'s language files', t => {
  const { status, lines } = run(fixture(t, {}));
  assert.equal(status, 0);
  assert.ok(lines.includes('i18n ok (features/library/library.js): library, 1 keys, 1 references'), lines.join('\n'));
  assert.ok(lines.includes('i18n ok (core/thing.js): shell, 1 keys, 1 references'), lines.join('\n'));
});

test('a key a module uses that its pair lacks fails, naming the module and the key', t => {
  const { status, stderr } = run(fixture(t, { 'features/library/library.js': "t('found'); t('missing');\n" }));
  assert.equal(status, 1);
  assert.match(stderr, /features\/library\/library\.js/);
  assert.match(stderr, /"missing"/);
});

test('English and Spanish must hold the same keys and the same placeholders', t => {
  const extra = run(fixture(t, { 'i18n/shell.es.js': "export default { close: 'Cerrar', open: 'Abrir' };\n" }));
  assert.equal(extra.status, 1);
  assert.match(extra.stderr, /"open"/);
  const placeholders = run(fixture(t, { 'i18n/library.es.js': "export default { found: 'encontradas' };\n" }));
  assert.equal(placeholders.status, 1);
  assert.match(placeholders.stderr, /placeholders/);
});

test('a module whose folder has no language files fails', t => {
  const { status, stderr } = run(fixture(t, { 'features/reader/reader.js': 'export {};\n' }));
  assert.equal(status, 1);
  assert.match(stderr, /i18n\/reader\.en\.js/);
});

test('a lone half of a pair fails', t => {
  const { status, stderr } = run(fixture(t, { 'i18n/export.en.js': 'export default {};\n' }));
  assert.equal(status, 1);
  assert.match(stderr, /i18n\/export\.es\.js/);
});

test('the lint runs when started through a symlinked path (macOS /var, the default TMPDIR)', t => {
  const real = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), 'l16-lint-real-'));
  const link = `${real}-link`;
  t.after(() => { fs.rmSync(link, { force: true }); fs.rmSync(real, { recursive: true, force: true }); });
  fs.copyFileSync(path.join(UI, 'lint.mjs'), path.join(real, 'lint.mjs'));
  fs.mkdirSync(path.join(real, 'i18n'));
  fs.writeFileSync(path.join(real, 'i18n', 'export.en.js'), 'export default {};\n');
  fs.symlinkSync(real, link);
  const { status, stderr } = run(link);
  assert.equal(status, 1, 'a lone half of a pair fails through the link too');
  assert.match(stderr, /i18n\/export\.es\.js/);
});
