// The setup feature's styles (setup.css): every colour is a token of css/tokens.css, and every
// text colour reaches 4.5:1 on the background it sits on, in both themes (UI-15). A rule that
// sets no background of its own may sit on any surface of the window (--bg, --sidebar,
// --surface), so it is held to all three.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const UI = path.join(HERE, '..', '..');
const CSS = fs.readFileSync(path.join(HERE, 'setup.css'), 'utf8');
const SURFACES = ['--bg', '--sidebar', '--surface'];

function tokens(selector) {
  const css = fs.readFileSync(path.join(UI, 'css', 'tokens.css'), 'utf8');
  const at = css.indexOf(`${selector} {`);
  const body = css.slice(css.indexOf('{', at) + 1, css.indexOf('}', at));
  return Object.fromEntries([...body.matchAll(/(--[\w-]+)\s*:\s*([^;]+);/g)].map(m => [m[1], m[2].trim()]));
}
const light = tokens(':root');
const THEMES = { light, dark: { ...light, ...tokens(':root[data-theme="dark"]') } };

function luminance(hex) {
  const [r, g, b] = [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255).map(v => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
const contrast = (a, b) => { const [x, y] = [luminance(a), luminance(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };

// Each rule: its selector and declarations, comments removed.
const RULES = [...CSS.replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/([^{}]+)\{([^}]*)\}/g)]
  .map(([, selector, body]) => ({ selector: selector.trim(), decls: Object.fromEntries([...body.matchAll(/([\w-]+)\s*:\s*([^;]+);?/g)].map(m => [m[1], m[2].trim()])) }));

test('setup.css styles the setup page, the notice and Health Check', () => {
  const selectors = RULES.map(rule => rule.selector).join('\n');
  for (const name of ['.setup', '.setup-card', '.setup-choice', '.setup-language-choice', '.setup-problem', '.setup-nav', '.setup-progress',
    '.health-row', '.health-status-ok', '.health-status-warning', '.health-status-error', '.health-details']) {
    assert.ok(selectors.includes(name), `${name} has a rule`);
  }
});

test('every colour in setup.css is a token: no literal colour', () => {
  assert.doesNotMatch(CSS.replace(/\/\*[\s\S]*?\*\//g, ''), /#[0-9a-f]{3,8}\b|rgba?\(|hsla?\(/i);
});

test('every text colour setup.css sets reaches 4.5:1 on its background, in both themes (UI-15)', () => {
  const low = [];
  let pairs = 0;
  for (const { selector, decls } of RULES) {
    const text = /^var\((--[\w-]+)\)$/.exec(decls.color ?? '')?.[1];
    if (!text) continue;
    const own = /^var\((--[\w-]+)\)$/.exec(decls.background ?? decls['background-color'] ?? '')?.[1];
    for (const [theme, values] of Object.entries(THEMES)) {
      for (const background of own ? [own] : SURFACES) {
        pairs += 1;
        const ratio = contrast(values[text], values[background]);
        if (!(ratio >= 4.5)) low.push(`${theme} ${selector}: ${text} on ${background} is ${ratio.toFixed(2)}:1`);
      }
    }
  }
  assert.ok(pairs >= 20, `checked ${pairs} pairs`);
  assert.deepEqual(low, []);
});
