// Building elements. `h(tag, props, ...children)` makes an element: `class`, `dataset`
// (data-* attributes), `on` (event listeners), and any other prop as an attribute (true is an
// empty attribute; false, null and undefined leave it out). A child that is a string becomes
// a text node, so words from the core or a transcript are never read as markup; arrays are
// flattened and null or false children are skipped. `icon(name)` makes one of the inline SVG
// icons (no icon fonts, no images), hidden from assistive technology: the control that holds
// it carries the label.

const SVG = 'http://www.w3.org/2000/svg';
const FILLED = { fill: 'currentColor', stroke: 'none' };

// Each icon on a 24 by 24 grid, drawn with the current text colour.
export const ICONS = Object.freeze({
  search: [['circle', { cx: 11, cy: 11, r: 6.5 }], ['path', { d: 'M16 16l4.5 4.5' }]],
  theme: [['circle', { cx: 12, cy: 12, r: 8 }], ['path', { d: 'M12 4a8 8 0 0 1 0 16z', ...FILLED }]],
  more: [6, 12, 18].map(cx => ['circle', { cx, cy: 12, r: 1.5, ...FILLED }]),
  close: [['path', { d: 'M6 6l12 12M18 6L6 18' }]],
  check: [['path', { d: 'M5 12.5l4.5 4.5L19 7.5' }]],
  warning: [['path', { d: 'M12 3.5l9.5 16.5h-19z' }], ['path', { d: 'M12 10v4.5M12 17.2v.1' }]],
  stopped: [['circle', { cx: 12, cy: 12, r: 8.5 }], ['path', { d: 'M9 9l6 6M15 9l-6 6' }]],
  disk: [['path', { d: 'M3.5 14.5h17v4h-17zM5 14.5L7.5 6h9l2.5 8.5' }], ['circle', { cx: 17, cy: 16.5, r: 0.9, ...FILLED }]],
  restart: [['path', { d: 'M19 12a7 7 0 1 1-2.05-4.95M19 4.5V8h-3.5' }]],
  previous: [['path', { d: 'M14.5 6l-6 6 6 6' }]],
  next: [['path', { d: 'M9.5 6l6 6-6 6' }]],
  trash: [['path', { d: 'M5 7h14' }], ['path', { d: 'M9.5 7V4.5h5V7' }], ['path', { d: 'M7 7l1 12.5h8L17 7' }], ['path', { d: 'M10.5 10.5v6M13.5 10.5v6' }]],
  restore: [['path', { d: 'M5 12a7 7 0 1 0 2.05-4.95' }], ['path', { d: 'M5 4.5V8h3.5' }]],
  reset: [['path', { d: 'M5 12a7 7 0 1 0 2.05-4.95' }], ['path', { d: 'M5 4.5V8h3.5' }]],
  export: [['path', { d: 'M12 4v11M7.5 8.5L12 4l4.5 4.5M5 14.5V20h14v-5.5' }]],
  play: [['path', { d: 'M8 5.5v13l10.5-6.5z', ...FILLED }]],
  pause: [['path', { d: 'M7.5 5.5h3v13h-3zM13.5 5.5h3v13h-3z', ...FILLED }]],
  stop: [['rect', { x: 7.5, y: 7.5, width: 9, height: 9, rx: 1.5, ...FILLED }]],
  skipBack: [['path', { d: 'M5 12a7 7 0 1 0 2.05-4.95M5 4.5V8h3.5' }], ['text', { x: 12.2, y: 15.4, 'font-size': 7, 'text-anchor': 'middle', ...FILLED }, '15']],
  skipForward: [['path', { d: 'M19 12a7 7 0 1 1-2.05-4.95M19 4.5V8h-3.5' }], ['text', { x: 11.8, y: 15.4, 'font-size': 7, 'text-anchor': 'middle', ...FILLED }, '15']],
  copy: [['path', { d: 'M9 8.5h10v11.5H9zM5 15.5V4h10' }]],
  rename: [['path', { d: 'M5 19l1-4.2L15.6 5.2l3.2 3.2L9.2 18z' }], ['path', { d: 'M13.4 7.4l3.2 3.2' }]],
  follow: [['path', { d: 'M12 5v11M7.5 11.5L12 16l4.5-4.5M6 19.5h12' }]],
  undo: [['path', { d: 'M9 7.5L5 11.5l4 4M5.5 11.5H14a5 5 0 0 1 0 10h-2' }]],
  move: [['path', { d: 'M5 12h13M14 7.5l4.5 4.5-4.5 4.5' }]],
  back: [['path', { d: 'M19 12H5.5' }], ['path', { d: 'M11 5.5L4.5 12l6.5 6.5' }]],
  download: [['path', { d: 'M12 4v11' }], ['path', { d: 'M7 10.5l5 5 5-5' }], ['path', { d: 'M5 19.5h14' }]],
  import: [['path', { d: 'M12 4v10m-4-4 4 4 4-4M5 15v4h14v-4' }]],
  folder: [['path', { d: 'M3.5 7.5a2 2 0 0 1 2-2h4l2 2h7a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2z' }]],
});

function setProps(element, props) {
  for (const [name, value] of Object.entries(props ?? {})) {
    if (name === 'on') for (const [type, listener] of Object.entries(value)) element.addEventListener(type, listener);
    else if (name === 'dataset') for (const [key, data] of Object.entries(value)) element.dataset[key] = data;
    else if (value === true) element.setAttribute(name, '');
    else if (value !== false && value != null) element.setAttribute(name, String(value));
  }
}

export function svgIcon(doc, name) {
  const shapes = ICONS[name];
  if (!shapes) throw new Error(`no icon named ${name}`);
  const svg = doc.createElementNS(SVG, 'svg');
  setProps(svg, { class: 'icon', viewBox: '0 0 24 24', 'aria-hidden': 'true', focusable: 'false', fill: 'none', stroke: 'currentColor', 'stroke-width': 1.6, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' });
  for (const [tag, attrs, text] of shapes) {
    const shape = doc.createElementNS(SVG, tag);
    setProps(shape, attrs);
    if (text) shape.textContent = text;
    svg.append(shape);
  }
  return svg;
}

export function dom(doc) {
  function add(element, children) {
    for (const child of children.flat(Infinity)) {
      if (child === null || child === undefined || child === false) continue;
      element.append(typeof child === 'string' || typeof child === 'number' ? doc.createTextNode(String(child)) : child);
    }
    return element;
  }
  function h(tag, props = {}, ...children) {
    const element = doc.createElement(tag);
    setProps(element, props);
    return add(element, children);
  }
  return { h, icon: name => svgIcon(doc, name), add };
}
