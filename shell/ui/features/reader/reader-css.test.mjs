// The reader's and the export sheet's styles (UI-15, UI-16): colours only from tokens.css, text
// at 4.5:1 on what the reader puts behind it, in both themes, and the transcript cheap to show
// however long it is. (css/css.test.mjs holds every file to no user-select none, no outline
// taken away, and the shared text colours on the shared surfaces.)
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const UI = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const read = name => fs.readFileSync(path.join(UI, name), 'utf8');
const FILES = ['features/reader/reader.css', 'features/export/export.css'];

function tokens(selector) {
  const css = read('css/tokens.css');
  const at = css.indexOf(`${selector} {`);
  const body = css.slice(css.indexOf('{', at) + 1, css.indexOf('}', at));
  return Object.fromEntries([...body.matchAll(/(--[\w-]+)\s*:\s*([^;]+);/g)].map(m => [m[1], m[2].trim()]));
}
const LIGHT = tokens(':root');
const THEMES = { light: LIGHT, dark: { ...LIGHT, ...tokens(':root[data-theme="dark"]') } };
function luminance(hex) {
  const [r, g, b] = [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255).map(v => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
const contrast = (a, b) => { const [x, y] = [luminance(a), luminance(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };
const rule = (css, selector) => new RegExp(`${selector.replace(/[[\]().*]/g, '\\$&')}\\s*\\{([^}]*)\\}`).exec(css)?.[1] ?? null;

test('the reader\'s and the export sheet\'s colours are tokens.css\'s, and each token they name exists', () => {
  for (const file of FILES) {
    const css = read(file);
    assert.doesNotMatch(css.replace(/\/\*[\s\S]*?\*\//g, ''), /#[0-9a-f]{3,8}\b|rgba?\(|hsla?\(/i, `${file} names a colour of its own`);
    for (const [, name] of css.matchAll(/var\((--[\w-]+)\)/g)) assert.ok(name in LIGHT, `${file}: ${name} is not a token`);
  }
});

test('the line being spoken is marked behind its text, which stays at 4.5:1 there in both themes', () => {
  const css = read('features/reader/reader.css');
  const playing = rule(css, '.piece[data-playing]');
  assert.ok(playing, 'reader.css marks .piece[data-playing]');
  const background = /background(?:-color)?\s*:\s*var\((--[\w-]+)\)/.exec(playing)?.[1];
  const colour = /(?:^|;|\s)color\s*:\s*var\((--[\w-]+)\)/.exec(playing)?.[1] ?? '--ink';
  assert.ok(background, 'a token background');
  for (const [theme, set] of Object.entries(THEMES)) {
    const ratio = contrast(set[colour], set[background]);
    assert.ok(ratio >= 4.5, `${theme}: ${colour} on ${background} is ${ratio.toFixed(2)}:1`);
  }
  assert.ok(rule(css, '.piece[data-marked]'), 'the line opened at is marked too (UI-5)');
});

test('a long transcript is drawn cheaply: each turn off screen is skipped until it is near (content-visibility)', () => {
  const turn = rule(read('features/reader/reader.css'), '.turn');
  assert.match(turn ?? '', /content-visibility\s*:\s*auto/);
  assert.match(turn ?? '', /contain-intrinsic-size\s*:/);
});

test('a line of a recording with no speakers has its time beside it, not above it; the rename field is the sheet\'s width', () => {
  const css = read('features/reader/reader.css');
  assert.match(rule(css, '.turn-plain') ?? '', /grid-template-columns\s*:/);
  assert.match(rule(css, '.rename-field') ?? '', /width\s*:\s*100%/);
});
