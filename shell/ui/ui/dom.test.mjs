import test from 'node:test';
import assert from 'node:assert/strict';
import { createDocument } from '../testing/fake-dom.js';
import { dom, ICONS } from './dom.js';

test('h builds an element with its attributes, class, data, listeners and children', () => {
  const doc = createDocument();
  const { h } = dom(doc);
  const clicks = [];
  const button = h('button', { class: 'icon-button', type: 'button', 'aria-label': 'More', dataset: { action: 'more' }, on: { click: () => clicks.push(1) } },
    'Open', null, false, [h('span', {}, ' menu')]);
  assert.equal(button.localName, 'button');
  assert.equal(button.className, 'icon-button');
  assert.equal(button.getAttribute('aria-label'), 'More');
  assert.equal(button.dataset.action, 'more');
  assert.equal(button.textContent, 'Open menu');
  button.click();
  assert.deepEqual(clicks, [1]);
});

test('text is always text, never markup', () => {
  const { h } = dom(createDocument());
  const p = h('p', {}, '<img src=x onerror=alert(1)>');
  assert.equal(p.textContent, '<img src=x onerror=alert(1)>');
  assert.equal(p.children.length, 0);
  assert.equal(p.innerHTML, '');
});

test('a true flag is an empty attribute; false, null and undefined leave it out', () => {
  const { h } = dom(createDocument());
  const input = h('input', { disabled: true, hidden: false, placeholder: null, title: undefined, 'aria-hidden': 'true' });
  assert.equal(input.getAttribute('disabled'), '');
  for (const name of ['hidden', 'placeholder', 'title']) assert.equal(input.hasAttribute(name), false, name);
  assert.equal(input.getAttribute('aria-hidden'), 'true');
});

test('icons are inline SVG hidden from assistive technology, and an unknown name is refused', () => {
  const { icon } = dom(createDocument());
  for (const name of Object.keys(ICONS)) {
    const svg = icon(name);
    assert.equal(svg.namespaceURI, 'http://www.w3.org/2000/svg');
    assert.equal(svg.getAttribute('aria-hidden'), 'true');
    assert.equal(svg.getAttribute('focusable'), 'false');
    assert.ok(svg.querySelectorAll('path, circle, rect').length > 0, name);
  }
  assert.equal(icon('skipBack').querySelector('text')?.textContent, '15');
  assert.equal(icon('skipForward').querySelector('text')?.textContent, '15');
  assert.ok(['search', 'theme', 'more', 'close', 'warning', 'stopped', 'play', 'back', 'import', 'undo'].every(name => name in ICONS));
  assert.throws(() => icon('rocket'), /no icon named rocket/);
});
