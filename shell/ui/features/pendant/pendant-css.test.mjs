// The pendant feature's CSS keeps to the tokens (UI-15): no literal colour, so every colour it
// sets is one css.test.mjs holds to its contrast; every text colour is one the token test
// checks on the surfaces this feature uses; --ember never colours text.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';

const css = fs.readFileSync(new URL('./pendant.css', import.meta.url), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');

test('no literal colour: every colour is a token', () => {
  assert.deepEqual(css.match(/#[0-9a-f]{3,8}\b|\brgba?\(|\bhsla?\(/gi) ?? [], []);
});

test('text is ink, muted, accent or danger, the colours held to 4.5:1 on the sidebar, the surface and the tints', () => {
  const colours = [...css.matchAll(/(?:^|[;{\s])color:\s*([^;]+);/g)].map(match => match[1].trim());
  assert.ok(colours.length > 10);
  for (const colour of colours) assert.ok(['var(--ink)', 'var(--muted)', 'var(--accent)', 'var(--danger)'].includes(colour) || colour === 'inherit', colour);
  assert.doesNotMatch(css, /(?:^|[;{\s])color:\s*var\(--ember\)\s*;[^}]*\b(font|text)/, '--ember is not a text colour');
});
