// The settings styles keep to the tokens (UI-15): no literal colour, each text colour one that
// css/css.test.mjs checks at 4.5:1 on the surfaces, each background a surface, a tint or a fill
// whose text colour is checked on it; and the label on the accent fill is the one checked there.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const CSS = fs.readFileSync(path.join(path.dirname(fileURLToPath(import.meta.url)), 'settings.css'), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');
const rules = [...CSS.matchAll(/([^{}]+)\{([^{}]*)\}/g)].map(([, selector, body]) => ({ selector: selector.trim(), body }));
const values = property => rules.flatMap(rule => [...rule.body.matchAll(new RegExp(`(?:^|;|\\s)${property}\\s*:\\s*([^;]+)`, 'g'))].map(m => ({ selector: rule.selector, value: m[1].trim() })));

test('no literal colour: every colour is a token', () => {
  assert.doesNotMatch(CSS, /#[0-9a-f]{3,8}\b/i);
  assert.doesNotMatch(CSS, /\b(rgb|rgba|hsl|hsla|hwb|lab|lch|oklch|color-mix)\(/i);
  assert.doesNotMatch(CSS, /:\s*(white|black|red|gray|grey)\b/i);
});

test('each text colour is one css.test.mjs checks; each background a surface, a tint or a fill', () => {
  const TEXT = new Set(['var(--ink)', 'var(--muted)', 'var(--accent)', 'var(--danger)', 'var(--warning)', 'var(--ok)', 'var(--on-accent)']);
  const BACKGROUND = new Set(['var(--bg)', 'var(--surface)', 'var(--sidebar)', 'var(--warning-tint)', 'var(--danger-tint)', 'var(--accent-fill)', 'var(--muted)', 'transparent']);
  for (const { selector, value } of values('color')) assert.ok(TEXT.has(value), `${selector}: color ${value}`);
  for (const { selector, value } of values('background')) assert.ok(BACKGROUND.has(value), `${selector}: background ${value}`);
  // The label colour for the accent fill, and only with it.
  for (const rule of rules.filter(one => /color:\s*var\(--on-accent\)/.test(one.body))) assert.match(rule.body, /background:\s*var\(--accent-fill\)/, rule.selector);
  // Muted fills only the switch's track, which holds no text.
  for (const rule of rules.filter(one => /background:\s*var\(--muted\)/.test(one.body))) assert.match(rule.selector, /^\.settings \.switch input$/);
});

test('shared class names in settings.css are scoped under .settings so Home styles never collide', () => {
  for (const { selector } of rules) {
    for (const part of selector.split(',').map(s => s.trim())) {
      if (/\.(day-part|people|person|person-actions|switch)\b/.test(part)) {
        assert.match(part, /^\.settings\b/, `unscoped selector collides with Home: ${part}`);
      }
    }
  }
});
