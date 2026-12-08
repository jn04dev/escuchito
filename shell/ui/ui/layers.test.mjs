import test from 'node:test';
import assert from 'node:assert/strict';
import { createLayers } from './layers.js';

test('Esc closes the layer opened last, then the one below it', () => {
  const layers = createLayers();
  const closed = [];
  layers.open({ close: () => closed.push('sheet') });
  layers.open({ close: () => closed.push('menu') });
  assert.equal(layers.size(), 2);
  assert.equal(layers.closeTop(), true);
  assert.equal(layers.closeTop(), true);
  assert.equal(layers.closeTop(), false);
  assert.deepEqual(closed, ['menu', 'sheet']);
});

test('a layer that closes itself leaves the stack without closing any other', () => {
  const layers = createLayers();
  const closed = [];
  const sheet = layers.open({ close: () => closed.push('sheet') });
  const menu = layers.open({ close: () => closed.push('menu') });
  sheet.release();
  assert.equal(layers.size(), 1);
  assert.equal(layers.top(), menu.layer);
  menu.release();
  menu.release();
  assert.equal(layers.closeTop(), false);
  assert.deepEqual(closed, []);
});
