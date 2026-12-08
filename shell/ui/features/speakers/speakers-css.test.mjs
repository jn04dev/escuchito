// The speakers feature's styles keep to the tokens (UI-15): no literal colour, every text
// colour one that css/css.test.mjs holds at 4.5:1 on every surface, and the one pair it does
// not check (ink on the highlighted name offer, --selection) computed here in both themes.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const css = fs.readFileSync(path.join(HERE, 'speakers.css'), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');
const tokens = fs.readFileSync(path.join(HERE, '..', '..', 'css', 'tokens.css'), 'utf8');

function block(selector) {
  const at = tokens.indexOf(`${selector} {`);
  const body = tokens.slice(tokens.indexOf('{', at) + 1, tokens.indexOf('}', at));
  return Object.fromEntries([...body.matchAll(/(--[\w-]+)\s*:\s*([^;]+);/g)].map(m => [m[1], m[2].trim()]));
}
const light = block(':root');
const dark = { ...light, ...block(':root[data-theme="dark"]') };
function luminance(hex) {
  const [r, g, b] = [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255).map(v => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
const contrast = (a, b) => { const [x, y] = [luminance(a), luminance(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };

test('the speakers styles hold no literal colour: every colour is a token', () => {
  assert.doesNotMatch(css, /#[0-9a-f]{3,8}\b/i);
  assert.doesNotMatch(css, /\b(rgb|rgba|hsl|hsla)\(/i);
});

test('every text colour the speakers styles set is one held at 4.5:1 on every surface, or on its own fill', () => {
  const colours = [...css.matchAll(/(?:^|[;{\s])color\s*:\s*var\((--[\w-]+)\)/g)].map(m => m[1]);
  assert.ok(colours.length > 5);
  for (const colour of colours) assert.ok(['--ink', '--muted', '--accent', '--danger', '--dusk', '--on-accent'].includes(colour), colour);
  assert.match(css, /\.clip-button\[aria-pressed="true"\]\s*\{[^}]*background\s*:\s*var\(--accent-fill\)[^}]*color\s*:\s*var\(--on-accent\)/);
});

test('ink on the highlighted name offer reaches 4.5:1 in both themes', () => {
  assert.match(css, /\.name-option\[aria-selected="true"\]\s*\{[^}]*background\s*:\s*var\(--selection\)/);
  for (const [theme, set] of Object.entries({ light, dark })) {
    const ratio = contrast(set['--ink'], set['--selection']);
    assert.ok(ratio >= 4.5, `${theme}: ${ratio.toFixed(2)}:1`);
  }
});

test('the voices slot is held to the main column, so only the strip of cards scrolls sideways (UI-16)', () => {
  assert.match(css, /\[data-slot="voices"\]\s*\{[^}]*min-width\s*:\s*0\s*;/);
  assert.match(css, /\.voice-cards\s*\{[^}]*overflow-x\s*:\s*auto/);
});
