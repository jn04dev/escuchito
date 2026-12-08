import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const CSS = path.dirname(fileURLToPath(import.meta.url));
const UI = path.dirname(CSS);
const read = name => fs.readFileSync(path.join(CSS, name), 'utf8');

// The custom properties of one rule block of tokens.css, by its selector.
function block(css, selector) {
  const at = css.indexOf(`${selector} {`);
  assert.ok(at >= 0, `tokens.css has no ${selector} block`);
  const body = css.slice(css.indexOf('{', at) + 1, css.indexOf('}', at));
  return Object.fromEntries([...body.matchAll(/(--[\w-]+)\s*:\s*([^;]+);/g)].map(m => [m[1], m[2].trim()]));
}

// WCAG 2 relative luminance and contrast ratio.
function luminance(hex) {
  const [r, g, b] = [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255).map(v => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
const contrast = (a, b) => { const [x, y] = [luminance(a), luminance(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };

const THEMES = () => {
  const css = read('tokens.css');
  const light = block(css, ':root');
  return { light, dark: { ...light, ...block(css, ':root[data-theme="dark"]') } };
};
const SURFACES = ['--bg', '--sidebar', '--surface'];
// Text colours and every background each is set on. Banners and toasts set ink and their tone
// on their tint; buttons set their label colour on their fill.
const TEXT_ON = [
  ...['--ink', '--muted', '--accent', '--danger', '--warning', '--ok', '--dusk'].map(text => [text, SURFACES]),
  ['--ink', ['--danger-tint', '--warning-tint']],
  ['--muted', ['--danger-tint', '--warning-tint']],
  ['--danger', ['--danger-tint']],
  ['--warning', ['--warning-tint']],
  ['--on-accent', ['--accent-fill']],
  ['--on-danger', ['--danger-fill']],
];

test('every colour token is a plain hex colour, and both themes set the same ones', () => {
  const { light } = THEMES();
  const dark = block(read('tokens.css'), ':root[data-theme="dark"]');
  const colours = tokens => Object.keys(tokens).filter(name => /^#/.test(tokens[name])).sort();
  for (const [name, value] of Object.entries(light)) if (/^#/.test(value)) assert.match(value, /^#[0-9a-f]{6}$/i, name);
  assert.deepEqual(colours(dark), colours(light));
});

test('body text reaches 4.5:1 on every surface it sits on, in both themes (UI-15)', () => {
  for (const [theme, tokens] of Object.entries(THEMES())) {
    for (const [text, backgrounds] of TEXT_ON) {
      for (const background of backgrounds) {
        const ratio = contrast(tokens[text], tokens[background]);
        assert.ok(ratio >= 4.5, `${theme}: ${text} ${tokens[text]} on ${background} ${tokens[background]} is ${ratio.toFixed(2)}:1`);
      }
    }
  }
});

// (--ember colours the mark, an SVG drawn in its current colour; it is not in TEXT_ON, so it
// is never checked, and so never allowed, as a text colour.)
test('the palette and type are the design reference\'s', () => {
  const { light, dark } = THEMES();
  assert.deepEqual([light['--bg'], light['--ink'], light['--accent'], light['--ember']], ['#F5F1E9', '#211C17', '#8C5015', '#C4863B']);
  assert.deepEqual([dark['--bg'], dark['--ink'], dark['--accent']], ['#1A1714', '#EDE7DC', '#E3B076']);
  assert.match(light['--font-serif'], /^"Iowan Old Style", Palatino, Georgia, serif$/);
  assert.match(light['--font-sans'], /-apple-system, system-ui/);
});

test('the focus ring stands out 3:1 from every surface, and nothing removes it', () => {
  for (const [theme, tokens] of Object.entries(THEMES())) {
    for (const surface of SURFACES) assert.ok(contrast(tokens['--focus'], tokens[surface]) >= 3, `${theme} focus on ${surface}`);
  }
  assert.match(read('base.css'), /:focus-visible\s*\{[^}]*outline\s*:\s*2px solid var\(--focus\)/);
  for (const file of uiFiles(UI, /\.css$/).filter(file => !/(styles|compact)\.css$/.test(file))) {
    assert.doesNotMatch(fs.readFileSync(file, 'utf8'), /outline\s*:\s*(none|0)\b/, path.relative(UI, file));
  }
});

test('reduced motion is respected: every transition and animation stops', () => {
  const rule = /@media \(prefers-reduced-motion: reduce\)\s*\{([\s\S]*?)\n\}/.exec(read('base.css'));
  assert.ok(rule, 'base.css has a reduced-motion rule');
  assert.match(rule[1], /transition-duration\s*:\s*0s\s*!important/);
  assert.match(rule[1], /animation-duration\s*:\s*0s\s*!important/);
  assert.match(rule[1], /scroll-behavior\s*:\s*auto\s*!important/);
});

function uiFiles(folder, pattern) {
  const out = [];
  for (const item of fs.readdirSync(folder, { withFileTypes: true })) {
    const full = path.join(folder, item.name);
    if (item.isDirectory()) { if (item.name !== 'third_party') out.push(...uiFiles(full, pattern)); }
    else if (pattern.test(item.name) && !/\.test\.mjs$/.test(item.name)) out.push(full);
  }
  return out;
}

test('nothing in the front end stops text being selected: no user-select none anywhere', () => {
  const files = uiFiles(UI, /\.(css|js|mjs|html)$/);
  assert.ok(files.length > 10);
  for (const file of files) {
    const text = fs.readFileSync(file, 'utf8');
    assert.doesNotMatch(text, /user-select\s*:\s*none/i, path.relative(UI, file));
    assert.doesNotMatch(text, /userSelect\s*(=|:)\s*['"]none/, path.relative(UI, file));
  }
});

test('the layout of UI-1: a 250 px sidebar, a reader over the right 62% of the main area', () => {
  const { light } = THEMES();
  assert.equal(light['--sidebar-width'], '250px');
  assert.equal(light['--reader-width'], '62%');
  const layout = read('layout.css');
  assert.match(layout, /\.app\s*\{[^}]*grid-template-columns\s*:\s*var\(--sidebar-width\) minmax\(0, 1fr\)/);
  assert.match(layout, /\.reader-layer\s*\{[^}]*width\s*:\s*var\(--reader-width\)/);
});

test('the root viewport never scrolls or rubber-bands; only inner panes scroll with contained overscroll', () => {
  const base = read('base.css');
  const layout = read('layout.css');
  const reader = fs.readFileSync(path.join(UI, 'features/reader/reader.css'), 'utf8');
  const compact = fs.readFileSync(path.join(UI, 'compact.css'), 'utf8');
  assert.match(base, /html,\s*body\s*\{[^}]*overflow\s*:\s*hidden/);
  assert.match(base, /html,\s*body\s*\{[^}]*overscroll-behavior\s*:\s*none/);
  assert.match(base, /#app\s*\{[^}]*height\s*:\s*100%[^}]*overflow\s*:\s*hidden[^}]*overscroll-behavior\s*:\s*none/);
  assert.match(layout, /\.app\s*\{[^}]*grid-template-rows\s*:\s*minmax\(0, 1fr\)/);
  assert.match(layout, /\.app\s*\{[^}]*overflow\s*:\s*hidden[^}]*overscroll-behavior\s*:\s*none/);
  assert.match(layout, /\.sidebar\s*\{[^}]*overflow\s*:\s*hidden[^}]*overscroll-behavior\s*:\s*none/);
  assert.match(layout, /\.sidebar-calendar\s*\{[^}]*min-height\s*:\s*0[^}]*overscroll-behavior\s*:\s*contain/);
  assert.match(layout, /\.main-column,\s*\.page\s*\{[^}]*min-height\s*:\s*0[^}]*overscroll-behavior\s*:\s*contain/);
  assert.match(reader, /\.reader-body\s*\{[^}]*min-height\s*:\s*0[^}]*overscroll-behavior\s*:\s*contain/);
  assert.match(compact, /html,\s*body\s*\{[^}]*overflow\s*:\s*hidden[^}]*overscroll-behavior\s*:\s*none/);
});
