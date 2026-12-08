// A small DOM for tests under `node --test`, which has none (and no package may be added).
// It holds elements and text, attributes, classes, `dataset`, `hidden`, bubbling events,
// focus, and simple selectors: tag, `#id`, `.class`, `[attr]`, `[attr="value"]`, joined by
// spaces (descendant) or `>` (child), in comma lists. It is not a browser: no layout, no
// styles beyond a plain `style` object, and `innerHTML` keeps its string unparsed.

const kebab = name => name.replace(/[A-Z]/g, letter => `-${letter.toLowerCase()}`);

export class FakeEvent {
  constructor(type, init = {}) {
    Object.assign(this, { bubbles: false, key: '', metaKey: false, ctrlKey: false, altKey: false, shiftKey: false, isComposing: false }, init);
    this.type = type;
    this.defaultPrevented = false;
    this.stopped = false;
  }
  preventDefault() { this.defaultPrevented = true; }
  stopPropagation() { this.stopped = true; }
}

class FakeNodeList {
  #nodes;
  constructor(nodes) {
    this.#nodes = nodes;
    nodes.forEach((node, at) => { Object.defineProperty(this, at, { value: node, enumerable: true }); });
    Object.freeze(this);
  }
  get length() { return this.#nodes.length; }
  item(at) { return this.#nodes[at] ?? null; }
  forEach(fn, self) { this.#nodes.forEach((node, at) => fn.call(self, node, at, this)); }
  entries() { return this.#nodes.entries(); }
  keys() { return this.#nodes.keys(); }
  values() { return this.#nodes.values(); }
  [Symbol.iterator]() { return this.#nodes.values(); }
}

class FakeNode {
  constructor(doc) {
    this.ownerDocument = doc;
    this.parentNode = null;
    this.childNodes = [];
    this.listeners = new Map();
  }
  get parentElement() { return this.parentNode instanceof FakeElement ? this.parentNode : null; }
  get textContent() { return this.childNodes.map(node => node.textContent).join(''); }
  addEventListener(type, listener) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(listener);
  }
  removeEventListener(type, listener) {
    const list = this.listeners.get(type) ?? [];
    const at = list.indexOf(listener);
    if (at >= 0) list.splice(at, 1);
  }
  dispatchEvent(event) {
    event.target ??= this;
    for (let node = this; node; node = node.parentNode) {
      event.currentTarget = node;
      for (const listener of [...(node.listeners.get(event.type) ?? [])]) listener.call(node, event);
      if (event.stopped || !event.bubbles) break;
    }
    return !event.defaultPrevented;
  }
  contains(other) {
    for (let at = other; at; at = at.parentNode) if (at === this) return true;
    return false;
  }
  append(...nodes) {
    for (const node of nodes) this.appendChild(typeof node === 'string' ? this.ownerDocument.createTextNode(node) : node);
  }
  appendChild(node) {
    node.parentNode?.removeChild(node);
    node.parentNode = this;
    this.childNodes.push(node);
    return node;
  }
  insertBefore(node, before) {
    if (!before) return this.appendChild(node);
    node.parentNode?.removeChild(node);
    node.parentNode = this;
    this.childNodes.splice(this.childNodes.indexOf(before), 0, node);
    return node;
  }
  removeChild(node) {
    const at = this.childNodes.indexOf(node);
    if (at >= 0) this.childNodes.splice(at, 1);
    node.parentNode = null;
    const doc = this.ownerDocument;
    if (doc && node.contains(doc.activeElement)) doc.activeElement = doc.body;
    return node;
  }
  remove() { this.parentNode?.removeChild(this); }
  replaceChildren(...nodes) {
    for (const node of [...this.childNodes]) this.removeChild(node);
    this.append(...nodes);
  }
  get children() { return this.childNodes.filter(node => node instanceof FakeElement); }
  // A NodeList, as in a browser: indexed, `length`, `item`, `forEach` and iteration, but no
  // `filter`, `map` or other Array method. A caller that needs one converts first.
  querySelectorAll(selector) {
    const found = [];
    const walk = node => {
      for (const child of node.children) {
        if (child.matches(selector)) found.push(child);
        walk(child);
      }
    };
    walk(this);
    return new FakeNodeList(found);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
}

class FakeText extends FakeNode {
  constructor(doc, data) {
    super(doc);
    this.data = String(data);
  }
  get textContent() { return this.data; }
  set textContent(value) { this.data = String(value); }
}

// One compound selector, for example `button.icon[data-action="theme"]`.
function compound(text) {
  const match = /^([a-zA-Z][\w-]*|\*)?((?:#[\w-]+|\.[\w-]+|\[[^\]]+\])*)$/.exec(text);
  if (!match) throw new Error(`fake-dom: selector not supported: ${text}`);
  const parts = match[2].match(/#[\w-]+|\.[\w-]+|\[[^\]]+\]/g) ?? [];
  return element => (!match[1] || match[1] === '*' || element.localName === match[1].toLowerCase()) && parts.every(part => {
    if (part[0] === '#') return element.id === part.slice(1);
    if (part[0] === '.') return element.classList.contains(part.slice(1));
    const attr = /^\[\s*([\w-]+)\s*(?:=\s*(?:"([^"]*)"|'([^']*)'|([^\]\s]*)))?\s*\]$/.exec(part);
    if (!attr) throw new Error(`fake-dom: selector not supported: ${part}`);
    const value = element.getAttribute(attr[1]);
    return attr[2] === undefined && attr[3] === undefined && attr[4] === undefined ? value !== null : value === (attr[2] ?? attr[3] ?? attr[4]);
  });
}

function matchesChain(element, steps) {
  const [last, ...rest] = steps;
  if (!last.test(element)) return false;
  if (!rest.length) return true;
  if (last.via === '>') return !!element.parentElement && matchesChain(element.parentElement, rest);
  for (let at = element.parentElement; at; at = at.parentElement) if (matchesChain(at, rest)) return true;
  return false;
}

function parse(selector) {
  return selector.split(',').map(one => {
    const tokens = one.trim().replace(/\s*>\s*/g, ' > ').split(/\s+/);
    const steps = [];
    let via = ' ';
    for (const token of tokens.reverse()) {
      if (token === '>') { steps[steps.length - 1].via = '>'; continue; }
      steps.push({ test: compound(token), via });
    }
    return steps;
  });
}

class FakeElement extends FakeNode {
  constructor(doc, tag, namespace = null) {
    super(doc);
    this.localName = tag.toLowerCase();
    this.tagName = namespace ? tag : tag.toUpperCase();
    this.namespaceURI = namespace;
    this.attributes = new Map();
    this.style = {};
    this.html = '';
    this.value = '';
    this.checked = false;
  }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  getAttribute(name) { return this.attributes.has(name) ? this.attributes.get(name) : null; }
  hasAttribute(name) { return this.attributes.has(name); }
  removeAttribute(name) { this.attributes.delete(name); }
  toggleAttribute(name, force = !this.hasAttribute(name)) {
    if (force) this.setAttribute(name, '');
    else this.removeAttribute(name);
    return force;
  }
  get id() { return this.getAttribute('id') ?? ''; }
  set id(value) { this.setAttribute('id', value); }
  get className() { return this.getAttribute('class') ?? ''; }
  // As in a browser, an SVG element's className is read-only (an SVGAnimatedString there):
  // its class is set with setAttribute.
  set className(value) {
    if (this.namespaceURI) throw new TypeError('Cannot set property className of #<SVGElement> which has only a getter');
    this.setAttribute('class', value);
  }
  get classList() {
    const names = () => this.className.split(/\s+/).filter(Boolean);
    const write = list => this.setAttribute('class', list.join(' '));
    return {
      contains: name => names().includes(name),
      add: (...more) => write([...new Set([...names(), ...more])]),
      remove: (...less) => write(names().filter(name => !less.includes(name))),
      toggle: (name, force = !names().includes(name)) => {
        write(force ? [...new Set([...names(), name])] : names().filter(one => one !== name));
        return force;
      },
    };
  }
  get dataset() {
    return new Proxy({}, {
      get: (_, key) => this.getAttribute(`data-${kebab(String(key))}`) ?? undefined,
      set: (_, key, value) => { this.setAttribute(`data-${kebab(String(key))}`, value); return true; },
      deleteProperty: (_, key) => { this.removeAttribute(`data-${kebab(String(key))}`); return true; },
    });
  }
  get hidden() { return this.hasAttribute('hidden'); }
  set hidden(value) { this.toggleAttribute('hidden', !!value); }
  get disabled() { return this.hasAttribute('disabled'); }
  set disabled(value) { this.toggleAttribute('disabled', !!value); }
  get type() { return this.getAttribute('type') ?? (this.localName === 'input' ? 'text' : ''); }
  set type(value) { this.setAttribute('type', value); }
  get isContentEditable() { return this.getAttribute('contenteditable') === 'true'; }
  get textContent() { return super.textContent; }
  set textContent(value) {
    for (const node of [...this.childNodes]) this.removeChild(node);
    this.html = '';
    if (value !== '' && value != null) this.appendChild(this.ownerDocument.createTextNode(value));
  }
  get innerHTML() { return this.html; }
  set innerHTML(value) {
    for (const node of [...this.childNodes]) this.removeChild(node);
    this.html = String(value);
  }
  matches(selector) { return parse(selector).some(steps => matchesChain(this, steps)); }
  closest(selector) {
    for (let at = this; at; at = at.parentElement) if (at.matches(selector)) return at;
    return null;
  }
  focus() {
    const doc = this.ownerDocument;
    if (doc.activeElement === this) return;
    doc.activeElement = this;
    this.dispatchEvent(new FakeEvent('focus'));
  }
  blur() { if (this.ownerDocument.activeElement === this) this.ownerDocument.activeElement = this.ownerDocument.body; }
  click() { if (!this.disabled) this.dispatchEvent(new FakeEvent('click', { bubbles: true })); }
  getBoundingClientRect() { return { top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 }; }
}

class FakeDocument extends FakeNode {
  constructor() {
    super(null);
    this.ownerDocument = this;
    this.documentElement = this.createElement('html');
    this.head = this.createElement('head');
    this.body = this.createElement('body');
    this.documentElement.append(this.head, this.body);
    this.appendChild(this.documentElement);
    this.activeElement = this.body;
  }
  createElement(tag) { return new FakeElement(this, tag); }
  createElementNS(namespace, tag) { return new FakeElement(this, tag, namespace); }
  createTextNode(data) { return new FakeText(this, data); }
  get textContent() { return null; }
}

export function createDocument() {
  return new FakeDocument();
}

// A key pressed on `target`: the event bubbles to the document, as a real keydown does.
export function keydown(target, key, modifiers = {}) {
  const event = new FakeEvent('keydown', { bubbles: true, key, ...modifiers });
  target.dispatchEvent(event);
  return event;
}
