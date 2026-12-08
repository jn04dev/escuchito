import test from 'node:test';
import assert from 'node:assert/strict';
import { createDocument, FakeEvent, keydown } from './fake-dom.js';

function tree() {
  const doc = createDocument();
  const nav = doc.createElement('nav');
  nav.className = 'bar top';
  const button = doc.createElement('button');
  button.dataset.action = 'theme';
  button.setAttribute('aria-label', 'Appearance');
  button.append('Theme');
  const list = doc.createElement('ul');
  const item = doc.createElement('li');
  item.id = 'first';
  list.append(item);
  nav.append(button, list);
  doc.body.append(nav);
  return { doc, nav, button, list, item };
}

test('selectors find by tag, id, class, attribute and value, through descendant and child steps', () => {
  const { doc, button, item } = tree();
  assert.equal(doc.querySelector('button[data-action="theme"]'), button);
  assert.equal(doc.querySelector('nav.bar > button'), button);
  assert.equal(doc.querySelector('.top #first'), item);
  assert.equal(doc.querySelector('body > li'), null);
  assert.equal(doc.querySelector('[aria-label=Appearance]'), button);
  assert.deepEqual(doc.querySelectorAll('li, button').length, 2);
  assert.equal(item.closest('nav'), item.parentElement.parentElement);
  assert.throws(() => doc.querySelector('li:first-child'), /not supported/);
});

test('text, classes, dataset and hidden read back as written', () => {
  const { nav, button } = tree();
  assert.equal(nav.textContent, 'Theme');
  nav.classList.toggle('top', false);
  nav.classList.add('wide');
  assert.equal(nav.className, 'bar wide');
  assert.equal(button.getAttribute('data-action'), 'theme');
  button.hidden = true;
  assert.equal(button.hasAttribute('hidden'), true);
  button.textContent = 'Tema';
  assert.equal(nav.textContent, 'Tema');
});

test('events bubble to the document unless stopped; a detached element reaches no one', () => {
  const { doc, button, nav } = tree();
  const heard = [];
  nav.addEventListener('click', () => heard.push('nav'));
  doc.addEventListener('click', () => heard.push('doc'));
  button.click();
  const stop = new FakeEvent('click', { bubbles: true });
  button.addEventListener('click', event => event.stopPropagation());
  button.dispatchEvent(stop);
  const loose = doc.createElement('div');
  loose.click();
  assert.deepEqual(heard, ['nav', 'doc']);
  assert.equal(keydown(nav, 'Escape').target, nav);
});

test('focus moves the active element, and removing the focused element returns focus to the body', () => {
  const { doc, button, nav } = tree();
  button.focus();
  assert.equal(doc.activeElement, button);
  nav.remove();
  assert.equal(doc.activeElement, doc.body);
});

test('querySelectorAll answers a NodeList, as a browser does: no Array methods', () => {
  const { doc, button, item } = tree();
  const found = doc.querySelectorAll('li, button');
  assert.equal(Array.isArray(found), false);
  assert.equal(found.length, 2);
  assert.equal(found[0], button);
  assert.equal(found.item(1), item);
  assert.equal(found.item(2), null);
  assert.deepEqual([...found], [button, item]);
  const seen = [];
  found.forEach(node => seen.push(node));
  assert.deepEqual(seen, [button, item]);
  for (const method of ['filter', 'map', 'find', 'some', 'every', 'reduce', 'indexOf', 'includes', 'slice', 'join'])
    assert.equal(found[method], undefined, method);
});
