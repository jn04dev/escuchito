// The library's styles (UI-15): colours come from the tokens only (css/tokens.css), and every
// background library.css mixes from them keeps the text drawn on it at 4.5:1 or more, in both
// themes, computed here (as css/css.test.mjs computes the tokens' own pairs).
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const CSS = fs.readFileSync(path.join(HERE, 'library.css'), 'utf8');
const TOKENS = fs.readFileSync(path.join(HERE, '..', '..', 'css', 'tokens.css'), 'utf8');

function block(css, selector) {
  const at = css.indexOf(`${selector} {`);
  assert.ok(at >= 0, `no ${selector} block`);
  const body = css.slice(css.indexOf('{', at) + 1, css.indexOf('}', at));
  return Object.fromEntries([...body.matchAll(/(--[\w-]+)\s*:\s*([^;]+);/g)].map(m => [m[1], m[2].trim()]));
}
const light = block(TOKENS, ':root');
const THEMES = { light, dark: { ...light, ...block(TOKENS, ':root[data-theme="dark"]') } };
const rgb = hex => [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16));
function luminance(channels) {
  const [r, g, b] = channels.map(v => v / 255).map(v => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
const contrast = (a, b) => { const [x, y] = [luminance(a), luminance(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };

// library.css's own mixed backgrounds: `--name: color-mix(in srgb, var(--a) N%, var(--b));`.
const MIXES = Object.fromEntries([...CSS.matchAll(/(--lib-[\w-]+)\s*:\s*color-mix\(in srgb, var\((--[\w-]+)\) (\d+)%, var\((--[\w-]+)\)\)\s*;/g)]
  .map(m => [m[1], { top: m[2], share: Number(m[3]) / 100, under: m[4] }]));
function colour(name, tokens) {
  if (tokens[name]) return rgb(tokens[name]);
  const mix = MIXES[name];
  assert.ok(mix, `no colour ${name}`);
  const [a, b] = [colour(mix.top, tokens), colour(mix.under, tokens)];
  return a.map((v, i) => Math.round(v * mix.share + b[i] * (1 - mix.share)));
}

// Each text colour and the library's backgrounds it is drawn on.
const TEXT_ON = [
  ['--ink', ['--lib-day-1', '--lib-day-2', '--lib-day-3', '--lib-day-4', '--lib-selected', '--lib-chip-date', '--lib-chip-person', '--lib-hover']],
  ['--muted', ['--lib-selected', '--lib-hover']],
  ['--warning', ['--lib-selected', '--lib-hover']],
  ['--danger', ['--lib-selected', '--lib-hover']],
];

test('the library\'s colours are the tokens\': no hex, rgb or hsl colour in library.css', () => {
  assert.doesNotMatch(CSS, /#[0-9a-f]{3,8}\b/i);
  assert.doesNotMatch(CSS, /\b(rgb|rgba|hsl|hsla)\(/i);
});

test('text on every background the library mixes reaches 4.5:1 in both themes (UI-15)', () => {
  const used = TEXT_ON.flatMap(([, backgrounds]) => backgrounds);
  assert.deepEqual(Object.keys(MIXES).filter(name => !name.startsWith('--lib-strip')).sort(), [...new Set(used)].sort(), 'every text background is checked');
  for (const [theme, tokens] of Object.entries(THEMES)) {
    for (const [text, backgrounds] of TEXT_ON) {
      for (const background of backgrounds) {
        const ratio = contrast(colour(text, tokens), colour(background, tokens));
        assert.ok(ratio >= 4.5, `${theme}: ${text} on ${background} is ${ratio.toFixed(2)}:1`);
      }
    }
  }
});

test('the calendar\'s four shades darken step by step, so more recorded reads as more', () => {
  for (const [theme, tokens] of Object.entries(THEMES)) {
    const steps = ['--sidebar', '--lib-day-1', '--lib-day-2', '--lib-day-3', '--lib-day-4'].map(name => contrast(colour(name, tokens), colour('--sidebar', tokens)));
    assert.deepEqual([...steps].sort((a, b) => a - b), steps, theme);
    assert.ok(steps[4] > 1.4, `${theme}: the darkest shade stands out (${steps[4].toFixed(2)}:1)`);
  }
});
