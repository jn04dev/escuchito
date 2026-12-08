// The language lint (UI-14): every label in English and Spanish, for every module.
//
// Modules are found by folder: every .js and .mjs file under shell/ui except tests, this
// file, the language files (`i18n/`), vendored files (`third_party/`) and the old front end.
// A module under `features/<name>/` translates from `i18n/<name>.en.js` and `.es.js`; every
// other module from `i18n/shell.*`. Each pair under `i18n/` must hold the same keys with the
// same placeholders, and every quoted key a module passes to `t(` must be in its pair.
//
// The old front end (`app.js` with `resources/`, `compact.js` with `compact-resources.js`) is
// checked as before, only while its files exist: they are loaded by dynamic import, so the
// lint needs no edit when they are removed (plan review I12).
//
// Prints one `i18n ok (<module>): ...` line per module and per language pair; on any problem
// prints them as JSON on stderr and exits 1.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const SKIPPED_FOLDERS = new Set(['i18n', 'resources', 'third_party', 'assets', 'node_modules']);
const OLD_FRONT_END = new Set(['app.js', 'compact.js', 'compact-resources.js', 'library.js']);
const OLD_ENTRIES = [
  { entry: 'app.js', load: async root => [await importDefault(root, 'resources/en.js'), await importDefault(root, 'resources/es.js')] },
  { entry: 'compact.js', load: async root => { const m = await importFile(root, 'compact-resources.js'); return [m.en, m.es]; } },
];
const KEY_CALL = /\bt\(\s*['"]([^'"]+)/g;

const importFile = (root, name) => import(pathToFileURL(path.join(root, name)).href);
const importDefault = async (root, name) => (await importFile(root, name)).default;
const usedKeys = source => [...source.matchAll(KEY_CALL)].map(match => match[1]);
const placeholders = text => [...String(text).matchAll(/\{(\w+)\}/g)].map(m => m[1]).sort().join(',');

function modules(root, folder = '') {
  const found = [];
  for (const item of fs.readdirSync(path.join(root, folder), { withFileTypes: true })) {
    const name = folder ? `${folder}/${item.name}` : item.name;
    if (item.isDirectory()) {
      if (!SKIPPED_FOLDERS.has(item.name)) found.push(...modules(root, name));
    } else if (/\.m?js$/.test(item.name) && !/\.test\.m?js$/.test(item.name)
      && name !== 'lint.mjs' && !(folder === '' && OLD_FRONT_END.has(item.name))) {
      found.push(name);
    }
  }
  return found.sort();
}

const dictionaryOf = module => (module.startsWith('features/') ? module.split('/')[1] : 'shell');

// Every pair under i18n/, by name; a half with no partner is reported by `checkPair`.
async function pairs(root) {
  const names = new Set();
  const folder = path.join(root, 'i18n');
  if (fs.existsSync(folder)) {
    for (const file of fs.readdirSync(folder)) {
      const match = /^(.+)\.(en|es)\.js$/.exec(file);
      if (match) names.add(match[1]);
    }
  }
  const out = new Map();
  for (const name of [...names].sort()) {
    const half = async language => {
      const file = `i18n/${name}.${language}.js`;
      return fs.existsSync(path.join(root, file)) ? importDefault(root, file) : file;
    };
    out.set(name, { en: await half('en'), es: await half('es') });
  }
  return out;
}

function checkPair(name, { en, es }) {
  const lost = [en, es].filter(half => typeof half === 'string');
  if (lost.length) return [{ pair: name, error: 'missing language file', files: lost }];
  const problems = [];
  const missing = Object.keys(en).filter(key => !(key in es));
  const extra = Object.keys(es).filter(key => !(key in en));
  const empty = Object.keys(en).filter(key => typeof en[key] !== 'string' || !en[key] || (key in es && (typeof es[key] !== 'string' || !es[key])));
  const differing = Object.keys(en).filter(key => key in es && placeholders(en[key]) !== placeholders(es[key]));
  if (missing.length || extra.length || empty.length) problems.push({ pair: name, missing, extra, empty });
  if (differing.length) problems.push({ pair: name, error: 'placeholders differ', keys: differing });
  return problems;
}

async function checkOld(root, lines, problems) {
  for (const { entry, load } of OLD_ENTRIES) {
    if (!fs.existsSync(path.join(root, entry))) continue;
    const [english, spanish] = await load(root);
    const keys = Object.keys(english);
    const missing = keys.filter(key => !(key in spanish));
    const extra = Object.keys(spanish).filter(key => !(key in english));
    const used = usedKeys(fs.readFileSync(path.join(root, entry), 'utf8'));
    const absent = [...new Set(used.filter(key => !(key in english)))];
    if (missing.length || extra.length || absent.length) problems.push({ entry, missing, extra, absent });
    else lines.push(`i18n ok (${entry}): ${keys.length} keys, ${used.length} references`);
  }
}

export async function lint(root) {
  const lines = [];
  const problems = [];
  const found = await pairs(root);
  const broken = new Set();
  for (const [name, pair] of found) {
    const trouble = checkPair(name, pair);
    if (trouble.length) { problems.push(...trouble); broken.add(name); }
    else lines.push(`i18n ok (i18n/${name}): ${Object.keys(pair.en).length} keys in English and Spanish`);
  }
  for (const module of modules(root)) {
    const name = dictionaryOf(module);
    const used = usedKeys(fs.readFileSync(path.join(root, module), 'utf8'));
    const pair = found.get(name);
    if (!pair) {
      problems.push({ module, error: 'no language files', files: [`i18n/${name}.en.js`, `i18n/${name}.es.js`] });
      continue;
    }
    if (broken.has(name)) continue;
    const absent = [...new Set(used.filter(key => !(key in pair.en)))];
    if (absent.length) problems.push({ module, pair: name, absent });
    else lines.push(`i18n ok (${module}): ${name}, ${Object.keys(pair.en).length} keys, ${used.length} references`);
  }
  await checkOld(root, lines, problems);
  return { lines, problems };
}

// Node names the main module by its real path, so compare real paths: started through a
// symlink (macOS /var, the default TMPDIR) the lint still runs.
if (process.argv[1] && fs.realpathSync(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const { lines, problems } = await lint(path.dirname(fileURLToPath(import.meta.url)));
  for (const line of lines) console.log(line);
  if (problems.length) {
    console.error(JSON.stringify(problems, null, 2));
    process.exit(1);
  }
}
